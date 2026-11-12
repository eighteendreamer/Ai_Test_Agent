"""Real Redis case replicas must match an original applied PostgreSQL vector."""
from __future__ import annotations

import asyncio
import os
import json
import subprocess
import sys
import logging
import multiprocessing
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.infrastructure.redis_vector_store import RedisVectorStore
from tests.test_case_embedding_application import case_vector_job, handler, vector_rows, prepared_application
from tests.test_embedding_job_recovery import embedding_job, expire
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_case_embedding_reconciliation import originals, cli_environment, invoking
from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.test_cases.embedding_replica_service import CaseEmbeddingReplicaService
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
from src.core.config import Settings
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from redis.exceptions import ResponseError


def isolated_redis(url, prefix):
    class IsolatedRedis(RedisVectorStore):
        def index_name(self, entity, version):
            return f"{prefix}index:{entity}:{version}"
        def prefix(self, entity, version):
            return f"{prefix}doc:{entity}:{version}:"
    return IsolatedRedis(url)


@pytest_asyncio.fixture
async def case_replica(case_vector_job):
    if os.getenv("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires real Redis vector service")
    h = case_vector_job
    suffix = uuid4().hex
    h.prefix = f"qa:test:case-replica:{suffix}:"
    h.redis = isolated_redis(h.settings.database.redis_url, h.prefix)
    try:
        await h.redis.connect()
        yield h
    finally:
        if h.redis._client is not None:
            for name in await h.redis._client.execute_command("FT._LIST"):
                if name.decode().startswith(h.prefix):
                    await h.redis._client.execute_command("FT.DROPINDEX", name, "DD")
            keys = [key async for key in h.redis._client.scan_iter(match=h.prefix + "*")]
            if keys:
                await h.redis._client.delete(*keys)
        await h.redis.close()


def replica_handler(h, endpoint):
    worker = handler(h, endpoint)
    worker._service._redis = h.redis
    return worker


def assert_replica_confirmation_only(h, before):
    """The new contract permits only replica evidence; every original fact stays exact."""
    after = originals(h)
    old = deepcopy(before)
    comparable = deepcopy(after)
    for record in comparable[h.jobs._table]:
        original = next(item["record"] for item in old[h.jobs._table]
            if item["record"]["task_id"] == record["record"]["task_id"])
        receipt = record["record"]["vector_replica"]
        assert receipt["status"] == "verified" and receipt["verified_at"]
        if original.get("vector_replica") is not None:
            assert {k:v for k,v in receipt.items() if k not in {"status", "verified_at"}} == {
                k:v for k,v in original["vector_replica"].items() if k not in {"status", "verified_at"}}
        record["record"]["vector_replica"] = original.get("vector_replica")
    assert comparable == old
    return after


@pytest.mark.asyncio
async def test_normal_replica_carries_the_actual_postgres_row_revision(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        document = await h.redis._client.hgetall(job.redis_key)
        physical = vector_rows(h)[0]["record"]
        assert b"_source_updated_at" in document, "case replica did not carry its authoritative vector row revision"
        from src.infrastructure.storage_utils import ensure_utc_datetime
        assert document[b"_source_updated_at"].decode() == ensure_utc_datetime(physical["updated_at"]).isoformat(timespec="microseconds")
        assert document[b"embedding"] == h.redis.pack_vector(job.provider_operation.response.vectors[0])
        assert job.status == "completed" and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_returned_key_without_target_write_does_not_complete_job(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        async def missing_write(**kwargs):
            return h.redis.prefix(kwargs["entity"], kwargs["embedding_version"]) + kwargs["point_id"]
        monkeypatch.setattr(h.redis, "upsert", missing_write)
        with pytest.raises(RuntimeError, match="replica"):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "replicating"
        assert job.vector_application is not None and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_independent_cli_previews_and_repairs_exact_original_without_provider(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        # A unique model selection yields a self-owned version while exercising
        # the CLI's real key convention, without overriding its constructor.
        endpoint.config.model_id += "-" + uuid4().hex
        version = EmbeddingRuntimeService._embedding_version(endpoint.config)
        redis = RedisVectorStore(h.settings.database.redis_url)
        index = redis.index_name("test_case", version)
        try:
            await redis.connect()
            assert index.encode() not in set(await redis._client.execute_command("FT._LIST"))
            worker = handler(h, endpoint)
            worker._service._redis = redis
            await worker(QueuedTask("1-0", h.payload))
            job = await h.jobs.get(h.payload["task_id"])
            original = await redis._client.hgetall(job.redis_key)
            await redis._client.delete(job.redis_key)
            before = originals(h)
            environment = cli_environment(h)
            command = [sys.executable, "-m", "src.cli.repair_case_embedding_replica", "--task-id", job.task_id]
            preview = await asyncio.to_thread(subprocess.run, command, env=environment, capture_output=True,
                text=True, encoding="utf-8", timeout=30)
            assert preview.returncode == 0, (preview.stdout, preview.stderr)
            assert json.loads(preview.stdout)["execute"] is False
            assert originals(h) == before and not await redis._client.exists(job.redis_key)
            environment["DATABASE__REDIS_URL"] = h.settings.database.redis_url
            execute = await asyncio.to_thread(subprocess.run, command + ["--execute"], env=environment,
                capture_output=True, text=True, encoding="utf-8", timeout=30)
            assert execute.returncode == 0, (execute.stdout, execute.stderr)
            result = json.loads(execute.stdout)
            assert result["replica"]["updated"] is True and result["replica"]["status"] == "verified"
            assert await redis._client.hgetall(job.redis_key) == original
            assert originals(h) == before and len(endpoint.requests) == 1
            for private in ("Valid login", "must-not-leak", "fixture-local-http-only", "vectors", "invocation_id"):
                assert private not in execute.stdout + execute.stderr
        finally:
            if redis._client is not None:
                if index.encode() in set(await redis._client.execute_command("FT._LIST")):
                    await redis._client.execute_command("FT.DROPINDEX", index, "DD")
            await redis.close()


@pytest.mark.asyncio
async def test_repair_reads_target_and_never_reinvokes_the_provider(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint)
        original_upsert = h.redis.upsert
        async def disconnected(**_kwargs):
            raise ConnectionError("local Redis write response was not observed")
        monkeypatch.setattr(h.redis, "upsert", disconnected)
        with pytest.raises(ConnectionError):
            await worker(QueuedTask("1-0", h.payload))
        before = originals(h)
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "replicating"
        monkeypatch.setattr(h.redis, "upsert", original_upsert)
        service = CaseEmbeddingReplicaService(h.vectors, h.redis)
        recovered = await service.repair(job.task_id)
        assert recovered.updated and len(endpoint.requests) == 1
        confirmed = assert_replica_confirmation_only(h, before)
        async def forbidden(**_kwargs):
            raise AssertionError("an already matching target was rewritten")
        monkeypatch.setattr(h.redis, "upsert", forbidden)
        repeated = await service.repair(job.task_id)
        assert not repeated.updated and recovered.redis_key == repeated.redis_key
        assert originals(h) == confirmed and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_late_first_publisher_cannot_overwrite_a_newer_original_job(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        entered, release = asyncio.Event(), asyncio.Event()
        original_upsert = h.redis.upsert
        sends = []
        async def pause_first(**kwargs):
            sends.append(kwargs)
            if len(sends) == 1:
                entered.set()
                await release.wait()
            return await original_upsert(**kwargs)
        monkeypatch.setattr(h.redis, "upsert", pause_first)
        first = asyncio.create_task(replica_handler(h, endpoint)(QueuedTask("1-0", h.payload)))
        try:
            await asyncio.wait_for(entered.wait(), 10)
            second_payload = {**h.payload, "task_id": h.payload["task_id"] + "_new-job"}
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                assert h.jobs.insert_job(cur, second_payload, table_name=h.jobs._table)
            await replica_handler(h, endpoint)(QueuedTask("2-0", second_payload))
            second = await h.jobs.get(second_payload["task_id"])
            before = await h.redis._client.hgetall(second.redis_key)
        except BaseException:
            release.set()
            await asyncio.gather(first, return_exceptions=True)
            raise
        finally:
            release.set()
        with pytest.raises((RuntimeError, ValueError)):
            await first
        assert sends[0]["source_updated_at"] < sends[1]["source_updated_at"]
        assert await h.redis._client.hgetall(second.redis_key) == before
        assert (await h.jobs.get(h.payload["task_id"])).status == "recovery_required"
        assert (await h.jobs.get(second_payload["task_id"])).status == "completed"
        assert len(endpoint.requests) == 2  # Two legitimate jobs, one send each.


@pytest.mark.asyncio
async def test_lost_redis_ack_is_queried_without_rewriting_or_changing_originals(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        original_upsert = h.redis.upsert
        async def lost_ack(**kwargs):
            await original_upsert(**kwargs)
            raise ConnectionError("local Redis ACK not observed after actual write")
        monkeypatch.setattr(h.redis, "upsert", lost_ack)
        with pytest.raises(ConnectionError):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "replicating"
        before = originals(h)
        source = await h.vectors.load_saved_replica_source(job.task_id)
        key = h.redis.prefix("test_case", source.embedding_version) + source.point_id
        target = await h.redis._client.hgetall(key)
        assert target
        async def forbidden(**kwargs):
            raise AssertionError("acknowledged target was rewritten")
        monkeypatch.setattr(h.redis, "upsert", forbidden)
        result = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(job.task_id)
        assert not result.updated and await h.redis._client.hgetall(key) == target
        assert_replica_confirmation_only(h, before)
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["embedding", "project_id", "status", "environment", "_source_updated_at"])
async def test_same_revision_cannot_hide_replica_content_drift(case_replica, field):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        original = await h.redis._client.hgetall(job.redis_key)
        value = h.redis.pack_vector([0., 1.]) if field == "embedding" else "drifted-value"
        if field == "_source_updated_at":
            await h.redis._client.hdel(job.redis_key, field)  # Legacy unversioned target.
        else:
            await h.redis._client.hset(job.redis_key, field, value)
        before = originals(h)
        result = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(job.task_id)
        assert result.updated and await h.redis._client.hgetall(job.redis_key) == original
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["source", "inactive", "vector", "proof", "no_proof", "not_applied", "active_owner"])
async def test_repair_cannot_publish_without_current_original_application(case_replica, change):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        if change != "not_applied":
            await h.vectors.upsert(record, execution=execution)
        if change != "active_owner":
            expire(h)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "source":
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"different source\"')")
            elif change == "inactive":
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
            elif change == "vector":
                cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            elif change == "proof":
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{vector_table}}','\"other_table\"')")
            elif change == "no_proof":
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=NULL")
        before = originals(h)
        with pytest.raises((RuntimeError, ValueError)):
            await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1
        assert not [key async for key in h.redis._client.scan_iter(match=h.prefix + "*")]
        assert not [name for name in await h.redis._client.execute_command("FT._LIST") if name.decode().startswith(h.prefix)]


@pytest.mark.asyncio
async def test_source_drift_after_actual_target_write_is_not_verified(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        upsert = h.redis.upsert
        async def write_then_change_source(**kwargs):
            key = await upsert(**kwargs)
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"different source\"')")
            return key
        monkeypatch.setattr(h.redis, "upsert", write_then_change_source)
        with pytest.raises(ValueError):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "replicating"
        assert job.vector_application is not None and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_cancellation_after_redis_write_preserves_queryable_effect_and_safe_logs(case_replica, monkeypatch, caplog):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        entered = asyncio.Event()
        upsert = h.redis.upsert
        async def write_then_wait(**kwargs):
            await upsert(**kwargs)
            entered.set()
            await asyncio.Event().wait()
        monkeypatch.setattr(h.redis, "upsert", write_then_wait)
        caplog.set_level(logging.INFO)
        pending = asyncio.create_task(replica_handler(h, endpoint)(QueuedTask("1-0", h.payload)))
        try:
            await asyncio.wait_for(entered.wait(), 15)
        finally:
            pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "replicating"
        before = originals(h)
        result = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(job.task_id)
        assert not result.updated and len(endpoint.requests) == 1
        assert_replica_confirmation_only(h, before)
        records = [record for record in caplog.records if record.message.startswith("case_embedding_replica_")]
        assert [r.message for r in records] == ["case_embedding_replica_receipt_saved", "case_embedding_replica_unconfirmed",
            "case_embedding_replica_receipt_saved", "case_embedding_replica_verified"]
        assert records[0].status == "intent_recorded" and records[2].status == "verified"
        assert records[1].error_type == "CancelledError" and records[1].task_id == job.task_id
        formatter = ContextFormatter(LOG_FORMAT)
        for record in records:
            ContextFilter().filter(record)
            output = formatter.format(record)
            assert job.task_id in output
            for private in ("Valid login", "must-not-leak", "fixture-local-http-only", "vectors", "invocation_id"):
                assert private not in output


def replica_process(settings_data, task_id, prefix, window, entered):
    async def run():
        settings = Settings.model_validate(settings_data)
        redis = isolated_redis(settings.database.redis_url, prefix)
        try:
            await redis.connect()
            upsert = redis.upsert
            async def paused(**kwargs):
                if window == "after_write":
                    await upsert(**kwargs)
                entered.set()
                await asyncio.Event().wait()
            redis.upsert = paused
            await CaseEmbeddingReplicaService(VectorStore(settings), redis).repair(task_id)
        finally:
            await redis.close()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["before_write", "after_write"])
async def test_independent_replica_producer_kill_queries_same_target_without_provider(case_replica, window):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        expire(h)
        before = originals(h)
        source = await h.vectors.load_saved_replica_source(execution.claim.task_id)
        key = h.redis.prefix("test_case", source.embedding_version) + source.point_id
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        process = ctx.Process(target=replica_process, args=(h.settings.model_dump(mode="json"), execution.claim.task_id,
            h.prefix, window, entered))
        process.start()
        try:
            assert await asyncio.to_thread(entered.wait, 25), f"replica producer missed {window}; exit={process.exitcode}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert not process.is_alive()
        assert bool(await h.redis._client.exists(key)) == (window == "after_write")
        result = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(execution.claim.task_id)
        assert result.updated == (window == "before_write")
        assert await h.redis._client.exists(key) and len(endpoint.requests) == 1
        assert_replica_confirmation_only(h, before)
        assert not (await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(execution.claim.task_id)).updated


@pytest.mark.asyncio
async def test_unknown_index_errors_are_observed_but_other_search_errors_propagate(case_replica, monkeypatch):
    h = case_replica
    request = dict(entity="test_case", embedding_version="fixture-v1", point_id="p1", vector=[1., 0.],
        metadata={"project_id": "p"}, source_updated_at=datetime(2026, 11, 12))
    assert not await h.redis.matches_replica(**request)
    async def unauthorized(*args):
        raise ResponseError("NOPERM local fixture")
    monkeypatch.setattr(h.redis._client, "execute_command", unauthorized)
    with pytest.raises(ResponseError, match="NOPERM"):
        await h.redis.matches_replica(**request)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["invoking", "unknown", "unavailable", "unrecorded"])
async def test_replica_repair_never_turns_unknown_response_into_invocation_rights(case_replica, status):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        if status != "unrecorded":
            operation = await invoking(h, endpoint)
            if status != "invoking":
                await h.jobs.record_provider_outcome(operation.model_copy(update={"status": status,
                    "completed_at": datetime.now(timezone.utc), "error_type": "FixtureUnknown"}))
            expire(h)
        before = originals(h)
        with pytest.raises(ValueError, match="not recorded or completed"):
            await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(h.payload["task_id"])
        assert originals(h) == before and not endpoint.requests
        assert not [key async for key in h.redis._client.scan_iter(match=h.prefix + "*")]
