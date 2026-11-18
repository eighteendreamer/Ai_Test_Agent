"""Model ledger readiness must preserve budgets, attempts and upload identities."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_framework_model_calls import (
    FrameworkModelBudgetExceeded, FrameworkModelBudgetMissing, FrameworkModelRecoveryRequired,
    PostgresFrameworkModelCalls,
)
from src.runtime.postgres_runtime_owner import runtime_owner_table
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_framework_model_calls import intent, policy, usage
from tests.test_framework_model_uploads import upload_target
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def model_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    h = p.h
    admin = PostgresFrameworkModelCalls(h.settings)
    await admin.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_preinitialized_components = ["framework_model_calls"]
    tables = {"budget": admin.budgets_table, "call": admin.calls_table, "upload": admin.uploads_table}
    history = [h.settings.database.postgres_agent_task_table, h.settings.database.postgres_agent_attempt_table,
        runtime_owner_table(h.settings), h.settings.database.postgres_session_table,
        h.settings.database.postgres_event_table]
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in tables.values():
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
            for table in history:
                cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, h=h, admin=admin, settings=runtime, tables=tables, history=history,
            owner=h.owner.runtime_owner, store=PostgresFrameworkModelCalls(runtime))
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in reversed(list(tables.values())):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
            for table in history:
                if table not in (h.settings.database.postgres_session_table, runtime_owner_table(h.settings)):
                    cur.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(
                        sql.Identifier(table), sql.Identifier(p.role)))


def physical_ledger(p):
    schema = _postgres_schema(p.h.settings)["tables"]
    result = {}
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        for table in [*p.tables.values(), *p.history]:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = (oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    return result


@pytest.mark.asyncio
async def test_preinitialized_model_ledger_preserves_phases_and_original_send_permissions(model_login):
    p = model_login
    h = p.h
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_ledger",
            (p.tables["call"],))
        assert not any(cur.fetchone().values())
    frozen = policy(h, max_calls=5, max_tokens=2000)
    await p.admin.freeze(p.owner, frozen)
    await h.tasks.begin(h.owner, resource_id="model-schema-test", fencing_token=1)
    selected = {phase: intent(position_version=1, request_sha256=hashlib.sha256(b'{"fixture":"upload"}').hexdigest())
        for phase in ("completed", "unknown", "invoking", "ready")}
    for phase, chosen in selected.items():
        await p.admin.prepare_initial(p.owner, chosen)
        if phase != "ready":
            assert (await p.admin.start(p.owner, chosen.attempt_id))[1] is True
        if phase == "completed":
            await p.admin.complete(p.owner, chosen.attempt_id, usage=usage())
        elif phase == "unknown":
            await p.admin.mark_unknown(p.owner, chosen.attempt_id, code="connection_lost")
    upload_id = uuid4().hex
    target = upload_target(h, selected["ready"], "request", upload_id)
    saved = await p.admin.prepare_evidence_upload(p.owner, selected["ready"],
        upload_id=upload_id, stage="request", target=target)
    snapshot = await p.admin.snapshot(h.binding)
    assert {call.phase for call in snapshot.calls} == set(selected)
    assert snapshot.reserved_calls == 4 and snapshot.charged_tokens == 670
    before = physical_ledger(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_ledger(p) == before, "Readiness changed a budget, attempt, owner or upload record"
    assert await p.store.snapshot(h.binding) == snapshot
    assert await p.store.get_evidence_upload(h.binding, upload_id) == saved
    assert await p.store.freeze(p.owner, frozen) == frozen
    with pytest.raises(ValueError, match="budget"):
        await p.store.freeze(p.owner, frozen.model_copy(update={"max_tokens": 2001}))
    for phase in ("completed", "unknown", "invoking"):
        assert (await p.store.start(p.owner, selected[phase].attempt_id))[1] is False
    # An unbound request-upload intent remains evidence, never send authority.
    with pytest.raises(FrameworkModelRecoveryRequired, match="request_upload_requires_reconciliation"):
        await p.store.start(p.owner, selected["ready"].attempt_id)
    assert physical_ledger(p) == before
    fresh = intent(position_version=1)
    await p.store.prepare_initial(p.owner, fresh)
    assert (await p.store.start(p.owner, fresh.attempt_id))[1] is True
    assert (await p.store.start(p.owner, fresh.attempt_id))[1] is False
    await p.store.complete(p.owner, fresh.attempt_id, usage=usage())
    with pytest.raises(FrameworkModelBudgetExceeded, match="calls"):
        await p.store.prepare_initial(p.owner, intent(position_version=1))
    changed = await p.store.snapshot(h.binding)
    assert changed.reserved_calls == 5 and changed.charged_tokens == 740
    assert changed.unknown_calls == 1
    assert await p.store.evidence_uploads(h.binding) == [saved]
    after = physical_ledger(p)
    await p.store.initialize()
    assert physical_ledger(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,damage", [
    (kind, damage) for kind in ("budget", "call", "upload") for damage in ("missing", "column", "key")
])
async def test_model_ledger_missing_contract_is_not_repaired(model_login, kind, damage):
    p = model_login
    table = p.tables[kind]
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {} CASCADE").format(sql.Identifier(table)))
        elif damage == "column":
            column = "policy" if kind == "budget" else "record"
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(table), sql.Identifier(column)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {} CASCADE").format(
                sql.Identifier(table), sql.Identifier(name)))
    before = physical_ledger(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_ledger(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,columns", [("budget", ("binding_id",)), ("upload", ("binding_id", "upload_id"))])
async def test_model_conflict_keys_must_be_immediate(model_login, kind, columns):
    p = model_login
    table = p.tables[kind]
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
        name = cur.fetchone()["conname"]
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {} CASCADE").format(
            sql.Identifier(table), sql.Identifier(name)))
        cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE ({}) DEFERRABLE").format(
            sql.Identifier(table), sql.SQL(",").join(sql.Identifier(column) for column in columns)))
    before = physical_ledger(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_ledger(p) == before


@pytest.mark.asyncio
async def test_model_readiness_does_not_fabricate_historical_budget(model_login):
    p = model_login
    before = physical_ledger(p)
    await p.store.initialize()
    with pytest.raises(FrameworkModelBudgetMissing):
        await p.store.frozen_policy(p.h.binding)
    with pytest.raises(FrameworkModelBudgetMissing):
        await p.store.prepare_initial(p.owner, intent(position_version=1))
    assert physical_ledger(p) == before


def test_model_ledger_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["framework_model_calls"])
    assert config.postgres_preinitialized_components == ["framework_model_calls"]
