"""Prepared resource intents survive runtime readiness without reassignment."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.docker_resource_cleanup import DockerResourceCleanup
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.runtime.resource_lease_manager import ExpiredResourceLease, RedisResourceLeaseManager
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def allocation_login(restricted_checkpoint_login, request):
    p = restricted_checkpoint_login
    settings = p.h.settings.model_copy(deep=True)
    prefix = "Allocation.Schema " if getattr(request, "param", "plain") == "quoted" else "allocation_schema_"
    table = prefix + uuid4().hex[:16]
    settings.database.postgres_resource_allocation_table = table
    admin = PostgresResourceAllocationStore(settings)
    await admin.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_resource_allocation_table = table
    runtime.database.postgres_preinitialized_components = ["resource_allocations"]
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, settings=runtime, admin_settings=settings, admin=admin, table=table,
            store=PostgresResourceAllocationStore(runtime))
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_allocations(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (sql.Identifier(p.table).as_string(),))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
    return oid, schema.get(p.table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("allocation_login", ["plain", "quoted"], indirect=True)
async def test_preinitialized_resource_intents_keep_original_lease_binding_and_cleanup_query(allocation_login):
    if os.environ.get("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires live Redis")
    p = allocation_login
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_intent",
            (sql.Identifier(p.table).as_string(),))
        assert not any(cur.fetchone().values())
    namespace = "qa:test:allocation-schema:" + uuid4().hex
    manager = RedisResourceLeaseManager(p.settings.database.redis_url,
        key_prefix=namespace, cleanup_stream=namespace + ":cleanup")
    await manager.connect()
    assert not [key async for key in manager._client.scan_iter(match=namespace + ":*")]
    try:
        await manager.configure_quota(scope="global", identifier="all", limit=3)
        seeds = []
        for index in range(2):
            lease = await manager.acquire(resource_type="docker", resource_id=f"intent-slot-{index}",
                worker_id="original", session_id=p.p.h.session_id, lease_seconds=300)
            allocation_id = uuid4().hex
            name = f"intent-only-{allocation_id}"
            await p.admin.prepare(allocation_id, lease, namespace=namespace, container_name=name)
            assert await manager.prepare_allocation(lease, allocation_id)
            seeds.append((allocation_id, lease, name))
        original_id, lease, name = seeds[0]
        await p.admin.bind(original_id, "a" * 64)
        assert await manager.bind(lease, "a" * 64)
        metadata = await manager._client.hgetall(namespace + ":lease:metadata")
        usage = await manager.usage_snapshot()
        before = physical_allocations(p)
        await p.store.initialize()
        await p.store.initialize()
        assert physical_allocations(p) == before
        assert await manager._client.hgetall(namespace + ":lease:metadata") == metadata
        assert await manager.usage_snapshot() == usage
        rows = await p.store.get_many([item[0] for item in seeds], namespace=namespace)
        assert rows[original_id]["container_id"] == "a" * 64
        assert rows[seeds[1][0]]["container_id"] is None
        assert await p.store.get_for_session(name, session_id=p.p.h.session_id, namespace=namespace) == rows[original_id]
        assert await p.store.get_for_session(name, session_id="foreign-session", namespace=namespace) is None
        assert await p.store.get_many([original_id], namespace=namespace + ":foreign") == {}
        await p.store.prepare(original_id, lease, namespace=namespace, container_name=name)
        await p.store.bind(original_id, "a" * 64)
        for changed_lease, changed_name in ((lease, name + "-changed"), (replace(lease, worker_id="foreign"), name)):
            with pytest.raises(ValueError, match="cannot be reassigned"):
                await p.store.prepare(original_id, changed_lease, namespace=namespace, container_name=changed_name)
        with pytest.raises(ValueError, match="already assigned"):
            await p.store.bind(original_id, "b" * 64)
        queries = []
        class DockerQuery:
            async def container_exists(self, container_id):
                queries.append(container_id)
                return False
        cleanup = DockerResourceCleanup(p.settings, allocations=p.store, namespace=namespace, docker=DockerQuery())
        expired = ExpiredResourceLease.from_payload({**rows[original_id]["lease_record"],
            "external_resource_id": rows[original_id]["container_id"]})
        observation = await cleanup.query_target(expired)
        assert observation.status == "absent" and queries == ["a" * 64]
        assert observation.absence_observation.allocation_id == original_id
        mismatch = await cleanup.query_target(replace(expired, worker_id="foreign"))
        assert mismatch.status == "unknown" and queries == ["a" * 64]
        assert physical_allocations(p) == before, "Readiness or an idempotent query rewrote the original intent"
        fresh = await manager.acquire(resource_type="docker", resource_id="intent-slot-new",
            worker_id="runtime", session_id=p.p.h.session_id, lease_seconds=300)
        fresh_id = uuid4().hex
        await p.store.prepare(fresh_id, fresh, namespace=namespace, container_name="runtime-intent-only")
        await p.store.bind(fresh_id, "c" * 64)
        assert (await p.store.get_many([fresh_id], namespace=namespace))[fresh_id]["container_id"] == "c" * 64
        after = physical_allocations(p)
        await p.store.initialize()
        assert physical_allocations(p) == after
    finally:
        keys = [key async for key in manager._client.scan_iter(match=namespace + ":*")]
        if keys:
            await manager._client.delete(*keys)
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "key", "deferred"])
async def test_resource_allocation_missing_contract_is_not_repaired(allocation_login, damage):
    p = allocation_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN lease_record").format(sql.Identifier(p.table)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (allocation_id) DEFERRABLE").format(sql.Identifier(p.table)))
    before = physical_allocations(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_allocations(p) == before


def test_resource_allocation_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["resource_allocations"])
    assert config.postgres_preinitialized_components == ["resource_allocations"]
