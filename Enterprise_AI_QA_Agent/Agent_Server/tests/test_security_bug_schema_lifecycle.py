"""Runtime Security Bug readiness preserves the original lifecycle history."""
from __future__ import annotations

import asyncio
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.security_testing_mode.security_bug_service import SecurityBugService
from src.modes.security_testing_mode.security_bug_store import PostgresSecurityBugStore
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema
from tests.test_security_bug_reproduction_package_api import _verified_header_campaign


@pytest_asyncio.fixture
async def security_bug_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    table = "bug_schema_" + uuid4().hex[:16]
    admin.database.postgres_security_bug_table = table
    original = PostgresSecurityBugStore(admin)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_security_bug_table = table
    runtime.database.postgres_preinitialized_components = ["security_bugs"]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, table=table,
            original=original, store=PostgresSecurityBugStore(runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_bugs(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (p.table,))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
    return oid, schema.get(p.table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.asyncio
async def test_security_bug_readiness_preserves_original_evidence_and_runtime_deduplication(security_bug_login):
    p = security_bug_login
    admin = SecurityBugService(p.original)
    # Reuse the original parsed header evidence fixture; it invokes no target.
    campaign = _verified_header_campaign("schema-original")
    bugs = await admin.sync_campaign(campaign, session_id="schema-original-session")
    selected = next(bug for bug in bugs if bug.affected_component == "x-frame-options")
    fixed = await admin.transition(selected.bug_id, status="fixed", fixed_version="fixture-fix",
        note="operator-reviewed lifecycle")
    originals = await p.original.list()
    before = physical_bugs(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_bug", (p.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_bugs(p) == before
    assert await p.store.list() == originals
    assert await p.store.get(fixed.bug_id) == fixed
    assert await p.store.list(target_fingerprint=fixed.target_fingerprint, status="fixed") == [fixed]
    runtime = SecurityBugService(p.store)
    with pytest.raises(ValueError, match="closure requires"):
        await runtime.transition(fixed.bug_id, status="closed")
    assert physical_bugs(p) == before
    candidate = next(bug for bug in bugs if bug.bug_id == fixed.bug_id)
    first_retests = list(candidate.retest_history)
    _, created = await p.store.upsert_observation(candidate)
    assert created is False
    repeated = await p.store.get(fixed.bug_id)
    assert repeated.status == "retest_failed" and repeated.fixed_version == "fixture-fix"
    assert repeated.retest_history == first_retests
    assert repeated.occurrence_count == fixed.occurrence_count
    next_campaign = _verified_header_campaign("schema-next")
    await asyncio.gather(
        runtime.sync_campaign(next_campaign.model_copy(deep=True), session_id="schema-next-session"),
        SecurityBugService(PostgresSecurityBugStore(p.settings)).sync_campaign(
            next_campaign.model_copy(deep=True), session_id="schema-next-session"),
    )
    merged = await p.store.get(fixed.bug_id)
    assert merged.bug_id == fixed.bug_id and merged.fingerprint == fixed.fingerprint
    assert merged.first_seen_at == fixed.first_seen_at
    assert merged.occurrence_count == fixed.occurrence_count + 1
    assert merged.retest_history[:len(first_retests)] == first_retests
    assert merged.evidence_refs[:len(fixed.evidence_refs)] == fixed.evidence_refs
    assert len(await p.store.list()) == len(originals)
    assert await p.store.get("missing") is None
    with pytest.raises(KeyError, match="not found"):
        await p.store.save(merged.model_copy(update={"bug_id": "missing"}))
    after = physical_bugs(p)
    await p.store.initialize()
    assert physical_bugs(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "record", "occurrence_count", "verification_level",
    "id_key", "fingerprint_key", "deferred_fingerprint"])
async def test_security_bug_missing_schema_contract_is_not_repaired(security_bug_login, damage):
    p = security_bug_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"record", "occurrence_count", "verification_level"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table), sql.Identifier(damage)))
        else:
            kind = "p" if damage == "id_key" else "u"
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (p.table, kind))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred_fingerprint":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (fingerprint) DEFERRABLE").format(
                    sql.Identifier(p.table)))
    before = physical_bugs(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_bugs(p) == before


def test_security_bug_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["security_bugs"])
    assert config.postgres_preinitialized_components == ["security_bugs"]
