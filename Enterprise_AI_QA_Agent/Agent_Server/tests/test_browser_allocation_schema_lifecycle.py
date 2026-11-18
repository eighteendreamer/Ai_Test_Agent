"""Runtime readiness preserves browser generations and original scope facts.

Scope descriptors are controlled inputs here, never observations of an OS Job.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import psutil
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def browser_login(restricted_checkpoint_login, request):
    p = restricted_checkpoint_login
    settings = p.h.settings.model_copy(deep=True)
    prefix = "Browser.Schema " if getattr(request, "param", "plain") == "quoted" else "browser_schema_"
    table = prefix + uuid4().hex[:16]
    settings.database.postgres_browser_allocation_table = table
    admin = PostgresBrowserAllocationStore(settings)
    await admin.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_browser_allocation_table = table
    runtime.database.postgres_preinitialized_components = ["browser_allocations"]
    sequence = None
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_get_serial_sequence(%s,'generation') AS sequence",
                (sql.Identifier(table).as_string(),))
            sequence = cur.fetchone()["sequence"]
            assert sequence
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, settings=runtime, admin_settings=settings, admin=admin, table=table,
            sequence=sequence, store=PostgresBrowserAllocationStore(runtime))
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
            if sequence is not None:
                # The ownership-negative test intentionally detaches this
                # fixture's sequence, so dropping its table cannot remove it.
                cur.execute(sql.SQL("DROP SEQUENCE IF EXISTS {}").format(
                    sql.Identifier(*postgres_relation_parts(sequence))))


def physical_browser(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (sql.Identifier(p.table).as_string(),))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (p.sequence,))
        sequence_oid = cur.fetchone()["oid"]
        sequence = None
        if sequence_oid:
            cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(
                sql.Identifier(*postgres_relation_parts(p.sequence))))
            sequence = dict(cur.fetchone())
    return (oid, schema.get(p.table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()), (sequence_oid, sequence)


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_login", ["plain", "quoted"], indirect=True)
async def test_browser_readiness_preserves_generations_legacy_and_closed_scopes(browser_login):
    if os.environ.get("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires live Redis")
    p = browser_login
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_intent",
            (sql.Identifier(p.table).as_string(),))
        assert not any(cur.fetchone().values())
    namespace = "qa:test:browser-schema:" + uuid4().hex
    manager = RedisResourceLeaseManager(p.settings.database.redis_url,
        key_prefix=namespace, cleanup_stream=namespace + ":cleanup")
    await manager.connect()
    assert not [key async for key in manager._client.scan_iter(match=namespace + ":*")]
    try:
        await manager.configure_quota(scope="global", identifier="all", limit=4)
        seeds = {}
        process = psutil.Process()
        for phase in ("legacy", "open", "closed"):
            lease = await manager.acquire(resource_type="browser", resource_id="intent-" + phase,
                worker_id="original", session_id=p.p.h.session_id, lease_seconds=300)
            allocation_id = uuid4().hex
            generation = await p.admin.prepare(allocation_id, lease, namespace=namespace,
                host_id="schema-host", session_name="intent-" + phase)
            assert await manager.prepare_allocation(lease, allocation_id)
            assert await manager.bind(lease, allocation_id)
            row = (await p.admin.get_many([allocation_id], namespace=namespace))[allocation_id]
            descriptor = {"scope_id": uuid4().hex,
                "owner": {"pid": process.pid, "created_at": process.create_time()}}
            closure = {"scope_id": descriptor["scope_id"], "closed_at": datetime.now(timezone.utc).isoformat(),
                "active_processes": 0, "spawned_roots": 0, "waited_processes": 0}
            if phase != "legacy":
                await p.admin.register_process_scope(row, descriptor)
                if phase == "closed":
                    await p.admin.close_process_scope(row, descriptor, closure)
            seeds[phase] = (allocation_id, generation, lease, row, descriptor, closure)
        before = physical_browser(p)
        metadata = await manager._client.hgetall(namespace + ":lease:metadata")
        usage = await manager.usage_snapshot()
        await p.store.initialize()
        await p.store.initialize()
        assert physical_browser(p) == before, "Readiness migrated scope facts or consumed a generation"
        assert await manager._client.hgetall(namespace + ":lease:metadata") == metadata
        assert await manager.usage_snapshot() == usage
        rows = await p.store.get_many([value[0] for value in seeds.values()], namespace=namespace)
        assert rows[seeds["legacy"][0]]["process_scope"] is None
        assert rows[seeds["open"][0]]["process_scope"]["state"] == "open"
        assert rows[seeds["closed"][0]]["process_scope"]["state"] == "closed"
        assert await p.store.get_many(list(rows), namespace=namespace + ":foreign") == {}
        closed_id, generation, lease, row, descriptor, closure = seeds["closed"]
        assert await p.store.get_for_scope(row["session_name"], namespace=namespace) == rows[closed_id]
        assert await p.store.close_process_scope(row, descriptor, closure) == rows[closed_id]["process_scope"]
        with pytest.raises(ValueError, match="reopen"):
            await p.store.register_process_scope(row, descriptor)
        with pytest.raises(ValueError, match="bound"):
            await p.store.bind(closed_id, [{"pid": process.pid, "created_at": process.create_time()}])
        with pytest.raises(ValueError, match="identity"):
            await p.store.close_process_scope({**row, "generation": generation + 1}, descriptor, closure)
        for changed_lease, name in ((lease, "changed-session"), (replace(lease, worker_id="foreign"), row["session_name"])):
            with pytest.raises(ValueError, match="cannot be reassigned"):
                await p.store.prepare(closed_id, changed_lease, namespace=namespace,
                    host_id="schema-host", session_name=name)
        assert physical_browser(p)[0] == before[0]
        # Normal INSERT ... ON CONFLICT may consume a sequence value even if
        # rejected. Readiness itself must never do so.
        stable = physical_browser(p)
        await p.store.initialize()
        assert physical_browser(p) == stable
        fresh = await manager.acquire(resource_type="browser", resource_id="intent-fresh",
            worker_id="runtime", session_id=p.p.h.session_id, lease_seconds=300)
        fresh_id = uuid4().hex
        fresh_generation = await p.store.prepare(fresh_id, fresh, namespace=namespace,
            host_id="schema-host", session_name="runtime-intent-only")
        assert fresh_generation > max(value[1] for value in seeds.values())
        await p.store.bind(fresh_id, [{"pid": process.pid, "created_at": process.create_time()}])
        assert (await p.store.get_many([fresh_id], namespace=namespace))[fresh_id]["generation"] == fresh_generation
        after = physical_browser(p)
        await p.store.initialize()
        assert physical_browser(p) == after
    finally:
        keys = [key async for key in manager._client.scan_iter(match=namespace + ":*")]
        if keys:
            await manager._client.delete(*keys)
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "key", "deferred", "default", "ownership", "privilege"])
async def test_browser_missing_schema_and_generation_contract_are_not_repaired(browser_login, damage):
    p = browser_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN process_scope").format(sql.Identifier(p.table)))
        elif damage in {"key", "deferred"}:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (allocation_id) DEFERRABLE").format(sql.Identifier(p.table)))
        elif damage == "default":
            cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN generation SET DEFAULT 0").format(sql.Identifier(p.table)))
        elif damage == "ownership":
            cur.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY NONE").format(
                sql.Identifier(*postgres_relation_parts(p.sequence))))
        else:
            cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                sql.Identifier(*postgres_relation_parts(p.sequence)), sql.Identifier(p.p.role)))
    before = physical_browser(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_browser(p) == before


def test_browser_allocation_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["browser_allocations"])
    assert config.postgres_preinitialized_components == ["browser_allocations"]
