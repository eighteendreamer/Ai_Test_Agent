"""Durable replica intent and observation must remain separate from job completion."""
from __future__ import annotations

import pytest
import asyncio
import json
import multiprocessing
import queue

from tests.test_case_embedding_replica import case_replica, replica_handler, isolated_redis, assert_replica_confirmation_only
from tests.test_case_embedding_application import case_vector_job, prepared_application
from tests.test_embedding_job_recovery import embedding_job, row, expire
from tests.test_embedding_sdk_attempts import embedding_endpoint
from src.infrastructure.redis_task_queue import QueuedTask
from src.application.test_cases.embedding_replica_service import CaseEmbeddingReplicaService
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_vector_store import RedisVectorStore
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
from tests.test_case_embedding_reconciliation import originals
from src.schemas.framework_approval import approval_value_hash
from tests.case_embedding_replica_process import confirmed_replica_producer


@pytest.mark.asyncio
async def test_replica_intent_is_durable_before_redis_write_and_verified_after_readback(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        upsert = h.redis.upsert
        intents = []
        async def inspect_before_send(**kwargs):
            original = row(h)
            assert original.get("vector_replica") is not None, "Redis write has no durable replica intent"
            intent = original["vector_replica"]
            assert intent["status"] == "intent_recorded" and intent["verified_at"] is None
            assert intent["operation_id"] == original["provider_operation"]["operation_id"]
            assert intent["row_sha256"] == original["vector_application"]["row_sha256"]
            intents.append(intent)
            return await upsert(**kwargs)
        monkeypatch.setattr(h.redis, "upsert", inspect_before_send)
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        final = row(h)
        assert len(intents) == 1
        receipt = final["vector_replica"]
        assert receipt["status"] == "verified" and receipt["verified_at"]
        assert {k:v for k,v in receipt.items() if k not in {"status", "verified_at"}} == {
            k:v for k,v in intents[0].items() if k not in {"status", "verified_at"}}
        assert final["status"] == "completed" and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_unobserved_redis_ack_leaves_original_intent_and_recovery_only_adds_confirmation(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        upsert = h.redis.upsert
        async def lost_ack(**kwargs):
            await upsert(**kwargs)
            raise ConnectionError("local Redis ACK not observed")
        monkeypatch.setattr(h.redis, "upsert", lost_ack)
        with pytest.raises(ConnectionError):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = row(h)
        assert before.get("vector_replica") is not None, "unknown Redis effect has no original intent"
        assert before["vector_replica"]["status"] == "intent_recorded"
        async def forbidden(**kwargs):
            raise AssertionError("existing target was rewritten")
        monkeypatch.setattr(h.redis, "upsert", forbidden)
        result = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(h.payload["task_id"])
        after = row(h)
        assert not result.updated and after["vector_replica"]["status"] == "verified"
        assert {k:v for k,v in after.items() if k != "vector_replica"} == {
            k:v for k,v in before.items() if k != "vector_replica"}
        assert after["status"] == "recovery_required" and len(endpoint.requests) == 1
        repeated = await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(h.payload["task_id"])
        assert not repeated.updated and row(h) == after


@pytest.mark.asyncio
async def test_readonly_observation_reports_historical_receipt_without_claiming_current_redis(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        await h.redis._client.delete(job.redis_key)
        before = originals(h)
        report = await h.vectors.reconcile_application(job.task_id)
        assert report.replica_recorded and report.replica_status == "verified"
        assert report.replica_operation_id == job.vector_replica.replica_operation_id
        assert report.replica_target_checked is False and originals(h) == before
        assert not await h.redis._client.exists(job.redis_key) and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_legacy_reader_preserves_absence_without_ddl_and_publisher_requires_migration(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN vector_replica")
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.replica_recorded is False and report.replica_status is None
        assert (await h.jobs.get(h.payload["task_id"])).vector_replica is None
        assert originals(h) == before
        with pytest.raises(Exception, match="vector_replica"):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert not [key async for key in h.redis._client.scan_iter(match=h.prefix + "*")]


@pytest.mark.asyncio
async def test_changed_target_namespace_is_not_granted_the_original_receipt(case_replica):
    from tests.test_case_embedding_replica import isolated_redis
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = originals(h)
        other = isolated_redis(h.settings.database.redis_url, h.prefix + "different:")
        try:
            await other.connect()
            with pytest.raises(ValueError, match="target differs"):
                await CaseEmbeddingReplicaService(h.vectors, other).repair(h.payload["task_id"])
        finally:
            await other.close()
        assert originals(h) == before and len(endpoint.requests) == 1
        assert not [key async for key in h.redis._client.scan_iter(match=h.prefix + "different:*")]


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_pg_receipt_commit_ack_loss_is_reconciled_without_changing_original_job(case_replica, monkeypatch, confirmed):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        save = h.vectors._record_replica_observation
        def lost_ack(source, target, verified, execution):
            result = save(source, target, verified, execution)
            if verified == confirmed:
                raise ConnectionError("local receipt commit ACK not observed")
            return result
        monkeypatch.setattr(h.vectors, "_record_replica_observation", lost_ack)
        with pytest.raises(ConnectionError):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = originals(h)
        job = await h.jobs.get(h.payload["task_id"])
        assert job.vector_replica.status == ("verified" if confirmed else "intent_recorded")
        assert job.status == "recovery_required" and len(endpoint.requests) == 1
        source = await h.vectors.load_saved_replica_source(job.task_id)
        key = h.redis.prefix("test_case", source.embedding_version) + source.point_id
        assert bool(await h.redis._client.exists(key)) == confirmed
        result = await CaseEmbeddingReplicaService(VectorStore(h.settings), h.redis).repair(job.task_id)
        assert result.updated == (not confirmed) and len(endpoint.requests) == 1
        after = assert_replica_confirmation_only(h, before)
        if confirmed:
            assert after == before


@pytest.mark.asyncio
@pytest.mark.parametrize("confirmed", [False, True])
async def test_receipt_final_update_fences_expiry_and_rolls_back_its_transaction(case_replica, monkeypatch, confirmed):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        read = h.vectors._read_replica_source
        record = h.vectors._record_replica_observation
        inside = {"expire": False}
        def expire_after_validation(cur, execution):
            source = read(cur, execution)
            if inside["expire"]:
                cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()-interval '1 second'")
            return source
        def fenced(source, target, verified, execution):
            inside["expire"] = verified == confirmed
            try:
                return record(source, target, verified, execution)
            finally:
                inside["expire"] = False
        monkeypatch.setattr(h.vectors, "_read_replica_source", expire_after_validation)
        monkeypatch.setattr(h.vectors, "_record_replica_observation", fenced)
        with pytest.raises(RuntimeError, match="authority changed before receipt commit"):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and len(endpoint.requests) == 1
        assert (job.vector_replica is not None) == confirmed
        if confirmed:
            assert job.vector_replica.status == "intent_recorded" and job.vector_replica.verified_at is None
        before = originals(h)
        result = await CaseEmbeddingReplicaService(VectorStore(h.settings), h.redis).repair(job.task_id)
        assert result.updated == (not confirmed)
        assert_replica_confirmation_only(h, before)


@pytest.mark.asyncio
async def test_concurrent_original_replica_repairs_commit_one_monotone_receipt(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        expire(h)
        before = originals(h)
        services = [CaseEmbeddingReplicaService(VectorStore(h.settings), h.redis) for _ in range(3)]
        results = await asyncio.gather(*(s.repair(execution.claim.task_id) for s in services))
        assert len({r.replica_operation_id for r in results}) == 1
        after = assert_replica_confirmation_only(h, before)
        repeated = await asyncio.gather(*(s.repair(execution.claim.task_id) for s in services))
        assert all(not r.updated for r in repeated) and originals(h) == after and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_target_identity_uses_effective_database_and_does_not_bind_credentials(case_replica):
    from redis.asyncio import Redis
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        source = await h.vectors.load_saved_replica_source(h.payload["task_id"])
        targets = []
        for url in ("redis://user:must-not-leak@localhost:6379/1?db=2", "redis://changed:changed@localhost:6379/2",
            "redis://user:must-not-leak@localhost:6379/1"):
            client = Redis.from_url(url)
            try:
                targets.append(RedisVectorStore(url, client=client).case_replica_target(source))
            finally:
                await client.aclose()
        assert targets[0] == targets[1] and targets[0].redis_sha256 != targets[2].redis_sha256
        assert "must-not-leak" not in targets[0].model_dump_json()


def test_confirmation_spawn_target_does_not_collect_unrelated_test_fixtures():
    import subprocess
    import sys
    from pathlib import Path

    script = """
import importlib
import sys
sys.path.insert(0, sys.argv[3])
module = importlib.import_module(sys.argv[1])
assert callable(getattr(module, sys.argv[2]))
fixtures = sorted(name for name in sys.modules if name.startswith(('tests.test_', 'test_')))
assert not fixtures, f'spawn target collected unrelated fixtures before entry: {fixtures}'
assert 'pytest' not in sys.modules and 'fastapi' not in sys.modules
print('fixture_independent_spawn_target')
"""
    result = subprocess.run([sys.executable, "-c", script, confirmed_replica_producer.__module__,
        confirmed_replica_producer.__name__, str(Path(__file__).resolve().parent)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "fixture_independent_spawn_target"


@pytest.mark.asyncio
async def test_independent_producer_kill_after_confirmation_commit_keeps_original_evidence(case_replica, request):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        expire(h)
        before = originals(h)
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        trace = ctx.Queue()
        process = ctx.Process(target=confirmed_replica_producer, args=(h.settings.model_dump(mode="json"),
            execution.claim.task_id, h.prefix, entered, trace))
        process.start()
        try:
            reached = await asyncio.to_thread(entered.wait, 25)
            events = []
            while True:
                try:
                    events.append(trace.get_nowait())
                except queue.Empty:
                    break
            request.node.user_properties.append(("producer_trace", json.dumps(events)))
            assert reached, f"producer missed confirmation commit; exit={process.exitcode}; trace={events}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
            trace.close()
        assert not process.is_alive() and process.exitcode != 0
        after = assert_replica_confirmation_only(h, before)
        result = await CaseEmbeddingReplicaService(VectorStore(h.settings), h.redis).repair(execution.claim.task_id)
        assert not result.updated and originals(h) == after and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("schema_version", True), ("schema_version", 2),
    ("scope", "unrelated"), ("operation_id", "different"), ("application_sha256", "0" * 64),
    ("row_sha256", "0" * 64), ("replica_operation_id", "0" * 64), ("status", "verified")])
async def test_invalid_receipt_is_never_adopted_as_replica_authority(case_replica, monkeypatch, field, value):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        async def disconnected(**kwargs):
            raise ConnectionError("local Redis not observed")
        monkeypatch.setattr(h.redis, "upsert", disconnected)
        with pytest.raises(ConnectionError):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET vector_replica=jsonb_set(vector_replica,%s,%s::jsonb)",
                ("{" + field + "}", json.dumps(value)))
        before = originals(h)
        with pytest.raises(ValueError, match="replica evidence"):
            await h.jobs.get(h.payload["task_id"])
        with pytest.raises(ValueError, match="replica evidence"):
            await h.vectors.reconcile_application(h.payload["task_id"])
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["vector_sha256", "metadata_sha256"])
async def test_rehashed_replica_intent_cannot_claim_different_original_content(case_replica, field):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        receipt = row(h)["vector_replica"]
        receipt["target"][field] = "0" * 64
        intent = {k:v for k,v in receipt.items() if k not in {"replica_operation_id", "status", "intent_at", "verified_at"}}
        receipt["replica_operation_id"] = approval_value_hash(intent)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET vector_replica=%s::jsonb", (json.dumps(receipt),))
        before = originals(h)
        with pytest.raises(ValueError, match="replica evidence"):
            await h.vectors.reconcile_application(h.payload["task_id"])
        with pytest.raises(ValueError, match="replica evidence"):
            await h.jobs.get(h.payload["task_id"])
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_target_changed_after_original_intent_never_gets_original_confirmation(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        matches, index, prefix = h.redis.matches_replica, h.redis.index_name, h.redis.prefix
        first = True
        async def switch_after_read(**kwargs):
            nonlocal first
            result = await matches(**kwargs)
            if first:
                first = False
                assert result is False
                monkeypatch.setattr(h.redis, "index_name", lambda entity, version: index(entity, version) + ":shifted")
                monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "shifted:")
            return result
        monkeypatch.setattr(h.redis, "matches_replica", switch_after_read)
        with pytest.raises(RuntimeError, match="target changed"):
            await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.vector_replica.status == "intent_recorded"
        assert job.vector_replica.verified_at is None and len(endpoint.requests) == 1
        source = await h.vectors.load_saved_replica_source(job.task_id)
        target = h.redis.case_replica_target(source)
        assert target != job.vector_replica.target and await h.redis._client.exists(target.redis_key)
