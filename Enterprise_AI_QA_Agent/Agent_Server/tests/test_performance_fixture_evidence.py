"""A failed live fixture must preserve unsettled cleanup authority and originals."""
import json
import os
from dataclasses import replace
from uuid import uuid4

from psycopg import sql
import pytest
from redis.asyncio import Redis

from src.application.docker_management_service import DockerCommandError
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from test_execution_worker_cli import isolated_runtime
from test_performance_public_http_live import restore_redis_baseline
from tests.test_resource_cleanup_worker import expired_lease


@pytest.mark.asyncio
@pytest.mark.parametrize("unsettled", ["lease", "quota", "settled"])
async def test_redis_baseline_never_erases_unsettled_cleanup(tmp_path, unsettled):
    # The actual inventory timeout left two retired allocations before finally
    # erased their registry. Keep the same keys/counts, without real capabilities.
    keys = {"qa:tasks:cleanup", "qa:quota:limits", "qa:session:owned:events"}
    if unsettled == "lease":
        keys.add("qa:lease:metadata")
    if unsettled == "quota":
        keys.add("qa:quota:usage")
    original_keys = keys.copy()
    deleted = []
    class Redis:
        async def scan_iter(self, **_kwargs):
            for key in sorted(keys):
                yield key
        async def hlen(self, key):
            return 2 if key == "qa:lease:metadata" and unsettled == "lease" else 0
        async def hgetall(self, key):
            return {"global:all": "2"} if key == "qa:quota:usage" and unsettled == "quota" else {}
        async def delete(self, *names):
            deleted.extend(names)
            keys.difference_update(names)
    if unsettled == "settled":
        await restore_redis_baseline(Redis(), [], tmp_path)
        assert not keys and set(deleted) == original_keys
        assert json.loads((tmp_path / "redis-cleanup.json").read_text(encoding="utf-8"))["restored"]
    else:
        with pytest.raises(AssertionError, match="unsettled cleanup"):
            await restore_redis_baseline(Redis(), [], tmp_path)
        assert not deleted and keys == original_keys
        evidence = json.loads((tmp_path / "redis-cleanup.json").read_text(encoding="utf-8"))
        assert evidence["restored"] is False and evidence["remaining_keys"] == sorted(original_keys)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1", reason="requires explicit isolated Redis")
@pytest.mark.parametrize("unsettled", ["lease", "quota"])
async def test_actual_redis_retains_original_unsettled_keys(tmp_path, unsettled):
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL")
    assert redis_url, "Explicit isolated Redis URL is required"
    redis = Redis.from_url(redis_url, decode_responses=False)
    owned_keys = ["qa:tasks:cleanup", "qa:lease:metadata" if unsettled == "lease" else "qa:quota:usage"]
    assert await redis.dbsize() == 0, "This fixture requires an empty isolated Redis database"
    try:
        await redis.xadd(owned_keys[0], {"payload": "owned-fixture-delivery"})
        await redis.hset(owned_keys[1], mapping={"fixture-owned": "2"})
        originals = {key: await redis.dump(key) for key in owned_keys}
        # The public helper uses decoded clients, matching its actual production-fixture caller.
        decoded = Redis.from_url(redis_url, decode_responses=True)
        try:
            with pytest.raises(AssertionError, match="unsettled cleanup"):
                await restore_redis_baseline(decoded, [], tmp_path)
        finally:
            await decoded.aclose()
        assert {key: await redis.dump(key) for key in owned_keys} == originals
    finally:
        # Only synthetic keys created above; no resource or real lease is attached.
        await redis.delete(*owned_keys)
        await redis.aclose()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1", reason="requires isolated PostgreSQL/MySQL and explicit Redis")
async def test_failed_runtime_exports_original_allocations_and_cleanup_receipts(tmp_path):
    expected = {}
    with pytest.raises(DockerCommandError, match="timed out"):
        async with isolated_runtime(tmp_path, seed_workspace_config=False) as (settings, *_):
            allocations = PostgresResourceAllocationStore(settings)
            receipts = PostgresResourceCleanupStore(settings)
            await allocations.initialize()
            await receipts.initialize()
            allocation_id, task_id = uuid4().hex, "fixture-cleanup-" + uuid4().hex
            lease = replace(expired_lease("docker", "fixture-inventory-slot", "a" * 64), allocation_id=allocation_id)
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("INSERT INTO {} (allocation_id,lease_namespace,lease_record,container_name,container_id) VALUES (%s,%s,%s::jsonb,%s,%s)").format(
                    sql.Identifier(settings.database.postgres_resource_allocation_table)),
                    (allocation_id, "qa", json.dumps(lease.__dict__), "owned-fixture-allocation", lease.external_resource_id))
            await receipts.begin(task_id, lease, worker_id="fixture-cleanup", namespace="qa")
            await receipts.finish(task_id, worker_id="fixture-cleanup", status="failed", error_type="DockerCommandError", lease=lease)
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                for field in ("postgres_resource_allocation_table", "postgres_resource_cleanup_table"):
                    cur.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(getattr(settings.database, field))))
                    expected[field] = json.loads(json.dumps([dict(row) for row in cur.fetchall()], default=str))
            raise DockerCommandError("Docker command timed out after 30s.")
    saved = json.loads((tmp_path / "postgres-finally.json").read_text(encoding="utf-8"))
    for field, rows in expected.items():
        assert field in saved, "Failed fixture must export allocation and receipt originals before dropping its database"
        assert saved[field] == rows
