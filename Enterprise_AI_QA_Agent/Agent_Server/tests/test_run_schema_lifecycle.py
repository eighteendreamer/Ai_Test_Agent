"""Prepared run storage retains original attempts, checkpoints and receipts."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.test_runs.run_store import PostgresTestRunStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.run_management import TestRunRecord as Run, TestRunItemRecord as Item, RunItemCompletion
from tests.test_suite_schema_lifecycle import (
    suite_login, suite, physical_suite, case_login, captured_draft,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def run_login(suite_login):
    p = suite_login
    suffix = uuid4().hex[:16]
    for settings in (p.admin_settings, p.settings):
        for field in ("test_run", "test_run_item", "test_run_attempt", "test_case_result"):
            setattr(settings.database, "postgres_" + field + "_table", field + "_schema_" + suffix)
    frozen = await p.original.create(*suite(p))
    original = PostgresTestRunStore(p.admin_settings)
    await original.initialize()
    await original.initialize_plan_revision_storage()
    p.settings.database.postgres_preinitialized_components.append("test_runs")
    relations = {"run": original._run_table, "item": original._item_table, "attempt": original._attempt_table,
        "result": original._result_table, "revision": original._plan_revision_table}
    tables = [relations[key] for key in ("revision", "result", "attempt", "item", "run")]
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        yield SimpleNamespace(base=p, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresTestRunStore(p.settings), tables=tables, relations=relations,
            frozen=frozen)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_runs(p):
    result = physical_suite(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


def run(p, *, now=None):
    now = now or datetime.now(timezone.utc)
    record = Run(id=str(uuid4()), project_id=p.frozen.suite.project_id, suite_id=p.frozen.suite.id,
        mode_key="api_testing", stats={"total": len(p.frozen.items), "queued": len(p.frozen.items)},
        created_at=now, updated_at=now)
    items = [Item(id=str(uuid4()), run_id=record.id, case_id=item.case_id, case_version_id=item.case_version_id,
        position=item.position, created_at=now, updated_at=now) for item in p.frozen.items]
    return record, items


def completion(*, status="passed", payload_hash="a" * 64):
    return RunItemCompletion(status=status, summary="Stored schema fixture, no Runner execution",
        actual={"zero": 0, "false": False, "null": None, "nested": {"原始": [0, False, None]}},
        payload_hash=payload_hash)


async def ready(p):
    await p.store.initialize()
    await p.store.initialize_plan_revision_storage()


@pytest.mark.asyncio
async def test_run_readiness_preserves_waiting_attempt_checkpoint_and_original_result(run_login):
    p = run_login
    now = datetime.now(timezone.utc)
    record, items = run(p, now=now)
    await p.original.create_run(record, items)
    claims = await p.original.claim_items(run_id=record.id, worker_id="original", limit=2, lease_seconds=90, now=now)
    assert len(claims) == 2
    first, attempt = claims[0]
    other, other_attempt = claims[1]
    for item, claimed in claims:
        await p.original.start_item(item.id, claimed.lease_token, now)
    payload = {"captured_case": p.base.cases[0][1].content_json, "values": [0, False, None]}
    saved = await p.original.save_checkpoint(first.id, attempt.lease_token, "schema-fixture", payload, None, now)
    approval_id = str(uuid4())
    # These IDs only exercise the original generic store metadata. Actual
    # approval/ToolJob admission is verified by the unchanged production tests.
    await p.original.mark_waiting_approval(first.id, attempt.lease_token, approval_id, str(uuid4()), now)
    failed = await p.original.complete_item(other.id, other_attempt.lease_token, completion(status="failed"), now)
    original = await p.original.get_run(record.id)
    before = physical_runs(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_run", (table,))
            assert not any(cur.fetchone().values())
    await ready(p)
    await ready(p)
    assert physical_runs(p) == before
    assert await p.store.get_run(record.id) == original
    assert await p.store.get_result(failed.id) == failed
    latest = await p.store.get_latest_attempt(first.id)
    assert latest.checkpoint_payload == saved.checkpoint_payload and latest.checkpoint_version == 1
    assert latest.status == "waiting_approval"
    assert [item.id for item in await p.store.list_waiting_approval_items()] == [first.id]
    assert await p.store.list_plan_revisions(record.id) == []
    assert await p.store.count_by_project(record.project_id) == 1
    records, more = await p.store.list_runs(project_id=record.project_id, status="running", limit=10, offset=0)
    assert records == [original.run] and not more
    assert physical_runs(p) == before
    with pytest.raises(ValueError, match="waiting for this approval"):
        await p.store.resume_waiting_approval(first.id, str(uuid4()), 90, now)
    assert physical_runs(p) == before
    resumed = await p.store.resume_waiting_approval(first.id, approval_id, 90, now)
    await p.store.start_item(first.id, resumed.lease_token, now)
    result = await p.store.complete_item(first.id, resumed.lease_token, completion(), now)
    assert result.actual == completion().actual
    assert await p.store.complete_item(first.id, resumed.lease_token, completion(), now) == result
    terminal = await p.store.get_run(record.id)
    assert terminal.run.status == "completed" and terminal.run.stats.passed == terminal.run.stats.failed == 1
    assert await p.store.claim_items(run_id=record.id, worker_id="terminal", limit=2, lease_seconds=90, now=now) == []
    assert await p.store.get_result(failed.id) == failed
    after = physical_runs(p)
    await ready(p)
    assert physical_runs(p) == after


@pytest.mark.asyncio
async def test_runtime_run_reclaims_latest_checkpoint_and_rejects_old_owner(run_login):
    p = run_login
    await ready(p)
    now = datetime.now(timezone.utc)
    record, items = run(p, now=now)
    await p.store.create_run(record, items)
    [(first, attempt)] = await p.store.claim_items(
        run_id=record.id, worker_id="first", limit=1, lease_seconds=30, now=now)
    await p.store.start_item(first.id, attempt.lease_token, now)
    saved = await p.store.save_checkpoint(first.id, attempt.lease_token, "saved", {"values": [0, False, None]}, None, now)
    later = now + timedelta(seconds=31)
    assert await p.store.recover_expired(record.id, later) == 1
    [(reclaimed, current)] = await p.store.claim_items(
        run_id=record.id, worker_id="second", limit=1, lease_seconds=30, now=later)
    assert reclaimed.id == first.id and current.id != attempt.id
    assert current.recovered_from_attempt_id == attempt.id
    assert current.checkpoint_payload == saved.checkpoint_payload and current.checkpoint_version == saved.checkpoint_version
    before = physical_runs(p)
    with pytest.raises(ValueError, match="lease token"):
        await p.store.heartbeat_item(first.id, attempt.lease_token, 30, later)
    with pytest.raises(ValueError, match="lease token"):
        await p.store.save_checkpoint(first.id, attempt.lease_token, "stale", {}, None, later)
    assert physical_runs(p) == before
    await p.store.start_item(first.id, current.lease_token, later)
    result = await p.store.complete_item(first.id, current.lease_token, completion(), later)
    cancelled = await p.store.cancel_run(record.id, "fixture cleanup", later)
    assert cancelled.run.status == "cancelled"
    assert [item.status for item in cancelled.items] == ["passed", "cancelled"]
    assert await p.store.get_result(result.id) == result
    assert await p.store.claim_items(run_id=record.id, worker_id="terminal", limit=2, lease_seconds=30, now=later) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("run", "missing"), ("item", "missing"), ("attempt", "missing"), ("result", "missing"), ("revision", "missing"),
    ("run", "plan_snapshots"), ("item", "regression_source_result_id"), ("attempt", "lease_token"),
    ("result", "payload_hash"), ("revision", "request_sha256"),
    ("run", "key"), ("item", "key"), ("attempt", "key"), ("result", "key"), ("revision", "key"),
    ("item", "position_key"), ("item", "version_key"), ("attempt", "attempt_key"),
    ("attempt", "token_key"), ("result", "item_key"), ("revision", "idempotency_key"),
])
async def test_run_schema_contract_is_checked_without_repair(run_login, relation, damage):
    p = run_login
    table = p.relations[relation]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage in {"missing", "key"}:
            dependencies = {"run": ("revision", "result", "attempt", "item"),
                "item": ("result", "attempt"), "attempt": ("result",), "result": (), "revision": ()}
            for child in dependencies[relation]:
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.relations[child])))
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"plan_snapshots", "regression_source_result_id", "lease_token", "payload_hash", "request_sha256"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT c.conname,ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord) AS columns "
                "FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) AND c.contype=%s",
                (table, "p" if damage == "key" else "u"))
            keys = cur.fetchall()
            expected = {"position_key": ("run_id", "position"), "version_key": ("run_id", "case_id", "case_version_id"),
                "attempt_key": ("run_item_id", "attempt_no"), "token_key": ("lease_token",),
                "item_key": ("run_item_id",), "idempotency_key": ("run_id", "idempotency_key")}
            name = keys[0]["conname"] if damage == "key" else next(
                row["conname"] for row in keys if tuple(row["columns"]) == expected[damage])
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_runs(p)
    with pytest.raises(ValueError, match="preinitialized"):
        if relation == "revision":
            await p.store.initialize_plan_revision_storage()
        else:
            await p.store.initialize()
    assert physical_runs(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["create", "result"])
async def test_runtime_run_transaction_boundaries_remain_atomic(run_login, boundary):
    p = run_login
    await ready(p)
    now = datetime.now(timezone.utc)
    record, items = run(p, now=now)
    if boundary == "create":
        items[1] = items[1].model_copy(update={"position": items[0].position})
        before = physical_runs(p)
        with pytest.raises(IntegrityError):
            await p.store.create_run(record, items)
        assert await p.store.get_run(record.id) is None
    else:
        await p.store.create_run(record, items)
        [(item, attempt)] = await p.store.claim_items(
            run_id=record.id, worker_id="atomic", limit=1, lease_seconds=90, now=now)
        await p.store.start_item(item.id, attempt.lease_token, now)
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT fixture_result_rejection CHECK (status <> 'passed')").format(
                sql.Identifier(p.original._item_table)))
        before = physical_runs(p)
        with pytest.raises(IntegrityError):
            await p.store.complete_item(item.id, attempt.lease_token, completion(), now)
        assert (await p.store.get_run(record.id)).results == []
    assert physical_runs(p) == before


def test_runs_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["test_runs"])
    assert config.postgres_preinitialized_components == ["test_runs"]
