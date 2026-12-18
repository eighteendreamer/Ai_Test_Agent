"""The CLI fixture must observe server disconnect after disposing its pool."""
from dataclasses import asdict, replace
from datetime import datetime, timezone
import json
import os
from threading import Timer
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.core.config import get_settings
from src.infrastructure.sqlalchemy_runtime import postgres_engine
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.runtime.resource_lease_manager import ResourceLease
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_case_plan_run_creation import _wait_for_postgres_backend_exit
from tests.test_resource_cleanup_worker import expired_lease


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires the original isolated PostgreSQL/MySQL/RustFS fixture and explicit Redis")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["empty", "other-group", "nonempty", "pending-empty"])
async def test_cli_agent_cleanup_checks_browser_group_even_without_docker(tmp_path, state):
    # §1307: --once connects both queues even with only a logical Agent delivery.
    async with Redis.from_url(os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"], decode_responses=True) as redis:
        async with isolated_runtime(tmp_path) as (settings, _, _, _, _):
            config = settings.orchestration
            stream, browser = config.cleanup_task_stream, config.browser_cleanup_task_stream
            group = config.redis_task_consumer_group + ":browser-cleanup"
            lease = replace(expired_lease("agent", "owned"), lease_token=uuid4().hex)
            task_id = "task_cleanup_" + lease.lease_token
            payload = dict(asdict(lease), task_id=task_id, task_type="cleanup_task", cleanup_stream=stream)
            await redis.xadd(stream, {"payload": json.dumps(payload)})
            await redis.xgroup_create(browser, group, id="0", mkstream=True)
            assert not await redis.xreadgroup(group, "worker", {browser: ">"})
            if state == "other-group":
                await redis.xgroup_create(browser, "unrelated", id="0")
            if state in {"nonempty", "pending-empty"}:
                message_id = await redis.xadd(browser, {"payload": "{}"})
                assert await redis.xreadgroup(group, "worker", {browser: ">"})
                if state == "pending-empty":
                    assert await redis.xdel(browser, message_id) == 1
                    assert await redis.xlen(browser) == 0
                    assert (await redis.xpending(browser, group))["pending"] == 1
                else:
                    assert await redis.xack(browser, group, message_id) == 1
            original = [await redis.dump(key) for key in (stream, browser)]
        try:
            records = json.loads((tmp_path / "postgres-finally.json").read_bytes())
            receipt, = records["postgres_resource_cleanup_table"]
            assert receipt["task_id"] == task_id and receipt["status"] == "skipped"
            if state == "empty":
                assert await redis.exists(stream, browser) == 0
            else:
                assert [await redis.dump(key) for key in (stream, browser)] == original
        finally:
            await redis.delete(stream, browser)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    "completed", "missing", "no_table", "failed", "skipped", "drift", "pending", "lag", "browser", "race",
])
async def test_cli_docker_cleanup_requires_original_completion_and_drained_streams(tmp_path, state, monkeypatch):
    # Synthetic external identity. Redis groups and the PG result commit are real.
    async with Redis.from_url(os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"], decode_responses=True) as redis:
        async with isolated_runtime(tmp_path) as (settings, _, _, _, _):
            config = settings.orchestration
            stream, browser = config.cleanup_task_stream, config.browser_cleanup_task_stream
            group = config.redis_task_consumer_group + ":cleanup"
            namespace = config.resource_lease_namespace
            keys = (stream, browser, namespace + ":quota:limits", namespace + ":fencing:docker")
            await redis.xgroup_create(stream, group, id="0", mkstream=True)
            await redis.xgroup_create(browser, config.redis_task_consumer_group + ":browser-cleanup",
                id="0", mkstream=True)
            await redis.hset(keys[2], "global:all", "1")
            await redis.set(keys[3], "7")
            lease = replace(expired_lease("docker", "slot", "a" * 64),
                lease_token=uuid4().hex, allocation_id=uuid4().hex)
            task_id = "task_cleanup_" + lease.lease_token
            payload = dict(asdict(lease), task_id=task_id, task_type="cleanup_task", cleanup_stream=stream)
            if state == "drift":
                payload["external_resource_id"] = "b" * 64
            message_id = await redis.xadd(stream, {"payload": json.dumps(payload)})
            if state != "lag":
                assert await redis.xreadgroup(group, "worker", {stream: ">"})
                if state != "pending":
                    assert await redis.xack(stream, group, message_id) == 1
            if state == "browser":
                await redis.xadd(browser, {"payload": "{}"})
            store = PostgresResourceCleanupStore(settings)
            if state != "no_table":
                await store.initialize()
            status = state if state in {"failed", "skipped"} else "completed"
            if state not in {"missing", "no_table"}:
                await store.begin(task_id, lease, worker_id="worker", namespace=namespace)
                await store.finish(task_id, worker_id="worker", status=status, lease=lease,
                    error_type="DockerCommandError" if state == "failed" else None)
            if state == "race":
                reconcile = PostgresResourceCleanupStore.reconcile

                async def concurrent_write(self, *args, **kwargs):
                    result = await reconcile(self, *args, **kwargs)
                    await redis.incr(keys[3])
                    return result

                monkeypatch.setattr(PostgresResourceCleanupStore, "reconcile", concurrent_write)
            original = [await redis.dump(key) for key in keys]
        try:
            if state == "completed":
                assert await redis.exists(*keys) == 0
            else:
                assert [await redis.dump(key) for key in keys[:3]] == original[:3]
                assert await redis.get(keys[3]) == ("8" if state == "race" else "7")
            records = json.loads((tmp_path / "postgres-finally.json").read_bytes())
            assert [row["status"] for row in records.get("postgres_resource_cleanup_table", [])] == (
                [] if state in {"missing", "no_table"} else [status])
        finally:
            await redis.delete(*keys)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [
    "paired", "inventory-first", "unpaired", "failed", "foreign", "wrong-id",
    "wrong-lease", "wrong-target", "unbound", "wrong-binding", "pending", "wrong-source", "foreign-original",
])
async def test_cli_inventory_delivery_requires_bound_original_and_drained_pair(tmp_path, state):
    # §1371–72: inventory and the normal release shared one operation and one SQL receipt.
    async with Redis.from_url(os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"], decode_responses=True) as redis:
        async with isolated_runtime(tmp_path) as (settings, _, _, _, _):
            config = settings.orchestration
            namespace, stream = config.resource_lease_namespace, config.cleanup_task_stream
            group = config.redis_task_consumer_group + ":cleanup"
            keys = (stream, config.browser_cleanup_task_stream, namespace + ":quota:limits",
                namespace + ":fencing:docker")
            await redis.xgroup_create(stream, group, id="0", mkstream=True)
            await redis.xgroup_create(keys[1], config.redis_task_consumer_group + ":browser-cleanup",
                id="0", mkstream=True)
            await redis.hset(keys[2], "global:all", "1")
            await redis.set(keys[3], "7")
            lease = replace(expired_lease("docker", "slot", "a" * 64),
                lease_token=uuid4().hex, allocation_id=uuid4().hex)
            source = ResourceLease(**{k: v for k, v in asdict(lease).items()
                if k in ResourceLease.__dataclass_fields__}, lease_expire_at=datetime.now(timezone.utc))
            allocations = PostgresResourceAllocationStore(settings)
            await allocations.initialize()
            await allocations.prepare(lease.allocation_id, source, namespace=namespace, container_name="slot")
            if state != "unbound":
                await allocations.bind(lease.allocation_id, "b" * 64 if state == "wrong-binding"
                    else lease.external_resource_id)
            row = (await allocations.get_many([lease.allocation_id], namespace=namespace))[lease.allocation_id]
            task_id = "task_cleanup_" + lease.lease_token
            normal = dict(asdict(lease), task_type="cleanup_task", task_id=task_id, cleanup_stream=stream)
            if state == "foreign-original":
                normal["cleanup_stream"] = "foreign"
            alias = dict(row["lease_record"], schema_version=1, task_type="cleanup_task",
                task_id=f"task_cleanup_orphan_{lease.allocation_id}_{lease.external_resource_id}",
                external_resource_id=lease.external_resource_id, cleanup_reason="orphan_inventory",
                created_at=row["created_at"].isoformat())
            alias.update({
                "foreign": {"cleanup_stream": "foreign"}, "wrong-id": {"task_id": task_id},
                "wrong-lease": {"lease_token": uuid4().hex}, "wrong-target": {"external_resource_id": "c" * 64},
                "wrong-source": {"created_at": "2000-01-01T00:00:00+00:00"},
            }.get(state, {}))
            deliveries = [alias] if state == "unpaired" else [normal, alias]
            if state == "inventory-first":
                deliveries.reverse()
            for payload in deliveries:
                message_id = await redis.xadd(stream, {"payload": json.dumps(payload)})
                assert await redis.xreadgroup(group, "worker", {stream: ">"})
                if state != "pending" or payload is normal:
                    assert await redis.xack(stream, group, message_id) == 1
            store = PostgresResourceCleanupStore(settings)
            await store.initialize()
            await store.begin(task_id, lease, worker_id="worker", namespace=namespace)
            status = "failed" if state == "failed" else "completed"
            await store.finish(task_id, worker_id="worker", status=status, lease=lease,
                error_type="DockerCommandError" if state == "failed" else None)
            original = [await redis.dump(key) for key in keys]
        try:
            records = json.loads((tmp_path / "postgres-finally.json").read_bytes())
            receipt, = records["postgres_resource_cleanup_table"]
            assert (receipt["task_id"], receipt["status"]) == (task_id, status)
            if state in {"paired", "inventory-first"}:
                assert await redis.exists(*keys) == 0
            else:
                assert [await redis.dump(key) for key in keys] == original
        finally:
            await redis.delete(*keys)


@pytest.mark.asyncio
async def test_cli_cleanup_waits_for_owned_server_disconnect_before_database_drop(tmp_path, monkeypatch):
    database = None
    held = None
    timer = None
    proof = {}
    try:
        async with isolated_runtime(tmp_path) as (settings, _, _, _, _):
            database = settings.database.postgres_database
            engine = postgres_engine(settings)
            held = engine.connect()
            backend_pid = held.exec_driver_sql("SELECT pg_backend_pid()").scalar()
            original_dispose = engine.dispose

            def dispose_with_delayed_server_disconnect(*args, **kwargs):
                nonlocal timer
                original_dispose(*args, **kwargs)
                # A real owned backend remains during the same boundary that
                # failed with count=1. No query/zero-connection assertion is mocked.
                timer = Timer(2, held.invalidate)
                timer.start()

            monkeypatch.setattr(engine, "dispose", dispose_with_delayed_server_disconnect)
            proof.update(database=database, backend_pid=backend_pid, disconnect_started_after_pool_dispose=True)
        proof["original_fixture_cleanup_completed"] = True
    finally:
        if timer is not None:
            timer.join(timeout=5)
            assert not timer.is_alive(), "The test-owned delayed disconnect did not finish"
        if held is not None:
            held.close()
        if "backend_pid" in proof:
            await _wait_for_postgres_backend_exit(get_settings(), proof["backend_pid"])
        # Preserve the original assertion failure, while removing only this
        # fixture's proven UUID database after its owned backend has closed.
        if database is not None:
            with postgres_engine(get_settings()).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                row = conn.exec_driver_sql("SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=%s", (database,)).first()
                if row is not None:
                    assert row[0] is True and database.startswith("up_execution_cli_")
                    assert conn.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=%s", (database,)).scalar() == 0
                    conn.exec_driver_sql(f'DROP DATABASE "{database}"')
                assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (database,)).first() is None
            proof["owned_database_absent_after_test"] = True
        (tmp_path / "cleanup-disconnect.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
