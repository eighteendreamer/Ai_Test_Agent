"""Prepared resource registrations retain cleanup journals and generation fences."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.resources.session_resource_service import SessionResourceService, reconcile_session_resource_cleanup
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.session_resource_store import PostgresSessionResourceStore
from src.schemas.session_resource import SessionResourceCleanupPolicy, SessionResourceKind, SessionResourceStatus
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def session_resource_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin_settings = p.h.settings.model_copy(deep=True)
    table = "resource_registration_" + uuid4().hex[:16]
    admin_settings.database.postgres_session_resource_table = table
    original = PostgresSessionResourceStore(admin_settings)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_session_resource_table = table
    runtime.database.postgres_preinitialized_components = ["session_resources"]
    try:
        with postgres_connect(admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        store = PostgresSessionResourceStore(runtime)
        yield SimpleNamespace(p=p, admin_settings=admin_settings, settings=runtime, table=table,
            original=original, store=store, service=SessionResourceService(store))
    finally:
        with postgres_connect(admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_resources(p):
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
async def test_preinitialized_resources_preserve_unknown_cleanup_without_repeating_effects(session_resource_login):
    p = session_resource_login
    session_id = p.p.h.session_id
    calls = []
    async def uncertain(resource_key, *, allocation_id):
        calls.append((resource_key, allocation_id))
        raise ConnectionError("controlled_cleanup_ack_unobserved")
    source = SessionResourceService(p.original, browser_cleanup=uncertain)
    unknown = await source.register(session_id=session_id, kind=SessionResourceKind.browser_session,
        resource_key="original-unknown", metadata={"allocation_id": uuid4().hex, "allocation_generation": 10})
    outcome = await source._cleanup_one(unknown, "session_completed")
    assert outcome.status == SessionResourceStatus.error and outcome.metadata["cleanup_state"] == "unknown"
    # Retain an active unknown journal as in the original no-replay regression.
    unknown = await p.original.mark_status(unknown.id, SessionResourceStatus.active)
    completed = await source.register(session_id=session_id, kind=SessionResourceKind.browser_profile,
        resource_key="original-profile")
    completed = await source._cleanup_one(completed, "session_completed")
    missing = await source.register(session_id=session_id, kind=SessionResourceKind.docker_container,
        resource_key="original-missing")
    await p.original.mark_status(missing.id, SessionResourceStatus.missing, {"retained": True})
    manual = await source.register(session_id=session_id, kind=SessionResourceKind.browser_profile,
        resource_key="manual-profile", cleanup_policy=SessionResourceCleanupPolicy.manual)
    before = physical_resources(p)
    original = await p.original.list(session_id)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_registration", (p.table,))
        assert not any(cur.fetchone().values())
    await p.service.initialize()
    await p.service.initialize()
    assert physical_resources(p) == before
    assert await p.store.list(session_id) == original
    assert reconcile_session_resource_cleanup(unknown, reason="session_completed").status == "unknown"
    assert reconcile_session_resource_cleanup(completed, reason="session_completed").status == "completed"
    async def forbidden(*args, **kwargs):
        pytest.fail("Readiness or original unknown cleanup was replayed")
    p.service.set_browser_cleanup(forbidden)
    cleaned = await p.service.cleanup_session(session_id, reason="session_completed")
    assert [item.id for item in cleaned] == [unknown.id]
    assert physical_resources(p) == before and len(calls) == 1
    active = await p.service.list_active(session_id)
    assert {item.id for item in active} == {unknown.id, manual.id}
    fresh = await p.service.register(session_id=session_id, kind=SessionResourceKind.browser_profile,
        resource_key="runtime-profile")
    await p.service.mark_released(session_id=session_id, kind=fresh.kind, resource_key=fresh.resource_key,
        reason="runtime")
    assert await p.store.mark_status("missing-id", SessionResourceStatus.released) is None
    after = physical_resources(p)
    await p.service.initialize()
    assert physical_resources(p) == after


@pytest.mark.asyncio
async def test_runtime_registration_keeps_original_browser_generation_and_released_identity(session_resource_login):
    p = session_resource_login
    source = SessionResourceService(p.original)
    old = await source.register(session_id=p.p.h.session_id, kind=SessionResourceKind.browser_session,
        resource_key="original-browser", metadata={"allocation_id": "original", "allocation_generation": 10})
    await p.original.mark_status(old.id, SessionResourceStatus.released)
    before = physical_resources(p)
    await p.service.initialize()
    assert physical_resources(p) == before
    for generation in (9, 10):
        saved = await p.service.register(session_id=old.session_id, kind=old.kind, resource_key=old.resource_key,
            metadata={"allocation_id": "stale", "allocation_generation": generation})
        assert saved.id == old.id and saved.status == SessionResourceStatus.released
        assert saved.metadata["allocation_id"] == "original"
    assert physical_resources(p) == before
    fresh = await p.service.register(session_id=old.session_id, kind=old.kind, resource_key=old.resource_key,
        metadata={"allocation_id": "replacement", "allocation_generation": 11})
    assert fresh.id == old.id and fresh.created_at == old.created_at
    assert fresh.status == SessionResourceStatus.active and fresh.metadata["allocation_id"] == "replacement"
    assert await p.store.list("foreign-session") == []
    stale = await p.store.save(old)
    assert stale.metadata == fresh.metadata and stale.status == SessionResourceStatus.active
    after = physical_resources(p)
    await p.service.initialize()
    assert physical_resources(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "id_key", "scope_key", "deferred_scope"])
async def test_resource_registration_missing_schema_contract_is_not_repaired(session_resource_login, damage):
    p = session_resource_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN metadata").format(sql.Identifier(p.table)))
        else:
            kind = "p" if damage == "id_key" else "u"
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (p.table, kind))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred_scope":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (session_id,kind,resource_key) DEFERRABLE").format(
                    sql.Identifier(p.table)))
    before = physical_resources(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.service.initialize()
    assert physical_resources(p) == before


def test_session_resources_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["session_resources"])
    assert config.postgres_preinitialized_components == ["session_resources"]
