"""A failed live fixture must preserve unsettled cleanup authority and originals."""
import json
import os
from pathlib import Path
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
from redis.asyncio import Redis

from src.application.docker_management_service import DockerCommandError
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore, reconcile_cleanup_receipt
from src.schemas.resource_cleanup_receipt import cleanup_snapshot, validate_cleanup_result_commit
from src.schemas.resource_cleanup import DockerResourceAbsenceObservation, DockerResourceQueryObservation
from test_execution_worker_cli import isolated_runtime
from test_performance_public_http_live import verify_redis_baseline
from tests.test_resource_cleanup_worker import expired_lease


@pytest.mark.parametrize("publish", [[], ["-p", "51497:5678"]])
def test_live_docker_create_cannot_pull_or_expose_mock_target(publish):
    from performance_live_fixture import offline_performance_command

    args = ["create", "--name", "qa-perf-mock-owned", *publish, "local-image", "-text", "owned"]
    original = args.copy()
    expected = ["-p", "127.0.0.1:51497:5678"] if publish else []
    assert offline_performance_command(args) == [
        "create", "--pull=never", "--name", "qa-perf-mock-owned", *expected, "local-image", "-text", "owned"]
    assert args == original
    assert offline_performance_command(["inspect", "owned"]) == ["inspect", "owned"]


@pytest.mark.asyncio
async def test_attached_timeout_retains_the_missing_command_before_cleanup(tmp_path, monkeypatch):
    from performance_live_fixture import ObservedPerformanceDocker
    from src.runtime.docker_resource_manager import DockerCommandTimeout, DockerResourceManager

    # §1380 had a successful create and rm but no start for the timed-out
    # JMeter container. Preserve the original timeout for execute() to handle.
    identity = "a" * 64
    timeout_error = DockerCommandTimeout("partial output", "partial diagnostic")
    calls = []

    async def command(self, args, *, timeout):
        calls.append((args, timeout))
        if args[0] == "start":
            raise timeout_error
        return 0, identity, ""

    monkeypatch.setattr(DockerResourceManager, "_command", command)
    commands = []
    docker = ObservedPerformanceDocker(None, evidence=tmp_path, commands=commands)
    assert await docker._command(["create", "local-image"], timeout=20) == (0, identity, "")
    with pytest.raises(DockerCommandTimeout) as error:
        await docker._command(["start", "--attach", identity], timeout=60)
    assert error.value is timeout_error
    path = tmp_path / "docker-commands.json"
    assert len(json.loads(path.read_bytes())) == 2
    assert await docker._command(["rm", "--force", identity], timeout=20) == (0, identity, "")
    assert json.loads(path.read_bytes()) == commands
    assert [row["args"] for row in commands] == [args for args, _ in calls]
    assert [row["exit_code"] for row in commands] == [0, None, 0]
    assert [row["timed_out"] for row in commands] == [False, True, False]
    assert [row["timeout_seconds"] for row in commands] == [20, 60, 20]
    assert all(row["elapsed_seconds"] >= 0 for row in commands)
    assert commands[1]["stdout_bytes"] == len(timeout_error.stdout.encode())
    assert commands[1]["stderr_bytes"] == len(timeout_error.stderr.encode())
    assert "partial" not in path.read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_typed_target_tracks_the_first_iteration_without_recording_header_values():
    import httpx
    from test_performance_typed_response_live import TypedTarget

    target = TypedTarget()
    port = target.start()
    try:
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", trust_env=False) as client:
            for path in ("/source", "/consumer", "/plain"):
                headers = {"X-Value": "null"} if path == "/consumer" else {}
                response = await client.get(path, headers=headers)
                assert response.status_code == 200
    finally:
        await target.close()
    assert [event["path"] for event in target.events] == ["/source", "/consumer", "/plain"]
    assert target.events[1]["header_matches"]
    for event in target.events:
        assert 0 < event["received_monotonic"] <= event["written_monotonic"]
        assert "null" not in event.values()


@pytest.mark.asyncio
@pytest.mark.parametrize("residual", ["retained", "foreign"])
async def test_public_http_final_check_preserves_unowned_and_unsettled_keys(tmp_path, residual):
    # §1282 retained one undelivered Docker cleanup. Preserve the captured
    # six-key shape without connecting to its DB or copying lease contents.
    prefix = "qa:test:lease:30f6a338ebdc4275:"
    stream = "qa:test:30f6a338ebdc4275:cleanup"
    keys = {prefix + tail for tail in ("fencing:docker", "lease:metadata", "quota:limits", "quota:usage")}
    keys.update({stream, stream + ":browser:local-browser-host"})
    if residual == "foreign":
        keys = {"qa:session:another-test:events"}
    original = keys.copy()

    class Redis:
        async def scan_iter(self, **kwargs):
            for key in sorted(keys):
                yield key

    with pytest.raises(AssertionError, match="unsettled cleanup"):
        await verify_redis_baseline(Redis(), [], tmp_path)
    assert keys == original
    evidence = json.loads((tmp_path / "redis-cleanup.json").read_text(encoding="utf-8"))
    assert not evidence["restored"] and evidence["remaining_keys"] == sorted(original)


@pytest.mark.asyncio
@pytest.mark.parametrize("unsettled", ["lease", "quota", "unproven", "settled"])
async def test_redis_baseline_never_erases_unsettled_cleanup(tmp_path, unsettled):
    # The actual inventory timeout left two retired allocations before finally
    # erased their registry. Keep the same keys/counts, without real capabilities.
    keys = {"qa:tasks:cleanup", "qa:quota:limits", "qa:session:owned:events"}
    if unsettled == "lease":
        keys.add("qa:lease:metadata")
    if unsettled == "quota":
        keys.add("qa:quota:usage")
    if unsettled == "settled":
        keys = set()  # The owning runtime has already removed the verified keys.
    original_keys = keys.copy()
    deleted = []
    class Redis:
        async def scan_iter(self, **_kwargs):
            for key in sorted(keys):
                yield key
        async def delete(self, *names):
            deleted.extend(names)
            keys.difference_update(names)
    if unsettled == "settled":
        await verify_redis_baseline(Redis(), [], tmp_path)
        assert not keys and not deleted
        assert json.loads((tmp_path / "redis-cleanup.json").read_text(encoding="utf-8"))["restored"]
    else:
        with pytest.raises(AssertionError, match="unsettled cleanup"):
            await verify_redis_baseline(Redis(), [], tmp_path)
        assert not deleted and keys == original_keys
        evidence = json.loads((tmp_path / "redis-cleanup.json").read_text(encoding="utf-8"))
        assert evidence["restored"] is False and evidence["remaining_keys"] == sorted(original_keys)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1", reason="requires explicit isolated Redis")
@pytest.mark.parametrize("unsettled", ["lease", "quota", "namespaced", "foreign"])
async def test_actual_redis_retains_original_unsettled_keys(tmp_path, unsettled):
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL")
    assert redis_url, "Explicit isolated Redis URL is required"
    redis = Redis.from_url(redis_url, decode_responses=False)
    owned_keys = ["qa:tasks:cleanup", "qa:lease:metadata" if unsettled == "lease" else "qa:quota:usage"]
    if unsettled == "namespaced":
        suffix = uuid4().hex[:16]
        owned_keys = [f"qa:test:{suffix}:cleanup", f"qa:test:lease:{suffix}:lease:metadata"]
    elif unsettled == "foreign":
        owned_keys = ["qa:test:foreign:cleanup", "qa:test:other:quota:limits"]
    assert await redis.dbsize() == 0, "This fixture requires an empty isolated Redis database"
    try:
        await redis.xadd(owned_keys[0], {"payload": "owned-fixture-delivery"})
        await redis.hset(owned_keys[1], mapping={"fixture-owned": "2"})
        originals = {key: await redis.dump(key) for key in owned_keys}
        # The public helper uses decoded clients, matching its actual production-fixture caller.
        decoded = Redis.from_url(redis_url, decode_responses=True)
        try:
            with pytest.raises(AssertionError, match="unsettled cleanup"):
                await verify_redis_baseline(decoded, [], tmp_path)
        finally:
            await decoded.aclose()
        assert {key: await redis.dump(key) for key in owned_keys} == originals
    finally:
        # Only synthetic keys created above; no resource or real lease is attached.
        await redis.delete(*owned_keys)
        await redis.aclose()
    async with Redis.from_url(redis_url, decode_responses=True) as decoded:
        await verify_redis_baseline(decoded, [], tmp_path)
        assert await decoded.dbsize() == 0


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
            query_id = await receipts.begin_target_query(task_id, lease, namespace="qa", observer_worker_id="fixture-observer")
            observed_at = datetime.now(timezone.utc)
            result = DockerResourceQueryObservation(status="absent", reason_code="container_absent", observed_at=observed_at,
                absence_observation=DockerResourceAbsenceObservation(container_id=lease.external_resource_id,
                    allocation_id=lease.allocation_id, lease_namespace="qa", observer_worker_id="fixture-observer", observed_at=observed_at))
            await receipts.finish_target_query(task_id, lease, query_id, result, namespace="qa", observer_worker_id="fixture-observer")
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                for field in ("postgres_resource_allocation_table", "postgres_resource_cleanup_table"):
                    cur.execute(sql.SQL("SELECT * FROM {}").format(sql.Identifier(getattr(settings.database, field))))
                    expected[field] = json.loads(json.dumps([dict(row) for row in cur.fetchall()], default=str))
                cur.execute(sql.SQL("SELECT * FROM {} ORDER BY sequence").format(receipts._queries))
                expected["resource_cleanup_queries"] = json.loads(json.dumps([dict(row) for row in cur.fetchall()], default=str))
            raise DockerCommandError("Docker command timed out after 30s.")
    saved = json.loads((tmp_path / "postgres-finally.json").read_text(encoding="utf-8"))
    for field, rows in expected.items():
        assert field in saved, "Failed fixture must export allocation and receipt originals before dropping its database"
        assert saved[field] == rows


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1", reason="requires isolated PostgreSQL/MySQL and explicit Redis")
async def test_exported_cleanup_postimages_reconcile_after_database_release(tmp_path):
    # §1282 had four completed rows and a fifth delivery without a receipt.
    # Include a failed transition too, and retain only synthetic identities.
    deliveries, originals = {}, {}
    async with isolated_runtime(tmp_path, seed_workspace_config=False) as (settings, *_):
        store = PostgresResourceCleanupStore(settings)
        await store.initialize()
        for index, status in enumerate(["completed"] * 4 + [None, "failed"]):
            task_id = "fixture-cleanup-" + uuid4().hex
            lease = replace(expired_lease("docker", f"slot-{index}", uuid4().hex * 2),
                allocation_id=uuid4().hex, lease_token=uuid4().hex)
            deliveries[task_id] = (lease, status)
            if status is None:
                continue
            await store.begin(task_id, lease, worker_id="fixture-cleanup", namespace="qa")
            await store.finish(task_id, worker_id="fixture-cleanup", status=status, lease=lease,
                error_type="DockerCommandError" if status == "failed" else None)
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                originals[task_id] = store._receipt(cur, task_id)["original"]

    saved = json.loads((tmp_path / "postgres-finally.json").read_bytes())
    for row in saved["postgres_resource_cleanup_table"]:
        with pytest.raises(ValueError, match="complete SQL postimage"):
            validate_cleanup_result_commit(row)
    assert saved["resource_cleanup_postimages"] == originals
    for task_id, (lease, status) in deliveries.items():
        snapshot = saved["resource_cleanup_postimages"].get(task_id)
        row = None if snapshot is None else {**cleanup_snapshot(snapshot).model_dump(), "original": snapshot}
        result = reconcile_cleanup_receipt(task_id, lease, row)
        assert result.receipt_status == status
        assert result.status == ("completed" if status == "completed" else "unknown")
        if row is not None:
            altered = {**row, "original": {**snapshot, "updated_at": "2020-01-01T00:00:00+00:00"}}
            assert reconcile_cleanup_receipt(task_id, lease, altered).status == "drifted"


@pytest.mark.asyncio
@pytest.mark.parametrize("failed", [True, False])
async def test_cleanup_wait_reports_actual_failure_without_turning_it_green(tmp_path, monkeypatch, failed):
    import performance_live_fixture as fixture
    captured = json.loads((Path(__file__).parent / "fixtures/performance_cleanup_failed_original.json").read_text(encoding="utf-8"))
    rows = captured["receipts"] if failed else captured["receipts"][:3]
    class Connection:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def cursor(self): return self
        def execute(self, *_): pass
        def fetchone(self): return {"existing": True}
        def fetchall(self): return rows
    monkeypatch.setattr(fixture, "postgres_connect", lambda _: Connection())
    async def unexpected_wait(*_):
        raise AssertionError("A terminal receipt must not be hidden behind a polling timeout")
    monkeypatch.setattr(fixture.asyncio, "sleep", unexpected_wait)
    settings = SimpleNamespace(database=SimpleNamespace(postgres_resource_cleanup_table="owned_cleanup"))
    child = SimpleNamespace(poll=lambda: None)
    evidence = tmp_path / "original-receipts.json"
    if failed:
        with pytest.raises(AssertionError, match="cleanup receipt failed") as caught:
            await fixture.wait_cleanup_receipts(settings, child, expected_count=4, evidence=evidence)
        assert captured["receipts"][-1]["task_id"] in str(caught.value)
        assert "DockerCommandError" in str(caught.value)
    else:
        assert await fixture.wait_cleanup_receipts(settings, child, expected_count=3, evidence=evidence) == rows
    assert json.loads(evidence.read_text(encoding="utf-8")) == rows
