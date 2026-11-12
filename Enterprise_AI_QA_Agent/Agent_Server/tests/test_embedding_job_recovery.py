"""A queue retry must not turn an unknown provider effect into a new send."""
from __future__ import annotations

import asyncio
import multiprocessing
import json
import os
from time import monotonic
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.model_clients.base import ProviderClientError
from src.application.test_cases.embedding_service import TestCaseEmbeddingService as EmbeddingService
from src.core.config import Settings, get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask, RedisTaskQueue
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.embedding_task_handler import EmbeddingTaskHandler
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.schemas.embedding_task import TestCaseEmbeddingTask as EmbeddingTask
from tests.live_postgres_config import LivePostgresTestConfig
from tests.test_embedding_runtime_cache import _FakeRedis
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_test_case_embedding_pipeline import _case, _version, _task_payload
from src.schemas.model_config import ModelConfigRecord
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.application.test_cases.case_store import PostgresTestCaseStore
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore


@pytest_asyncio.fixture
async def embedding_job():
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL")
    settings = get_settings().model_copy(deep=True)
    suffix = uuid4().hex[:12]
    settings.database.postgres_embedding_job_table = "embedding_receipt_" + suffix
    settings.database.postgres_test_case_table = "case_apply_case_" + suffix
    settings.database.postgres_test_case_version_table = "case_apply_version_" + suffix
    settings.database.postgres_test_case_embedding_table = "case_apply_vector_" + suffix
    jobs = PostgresEmbeddingJobStore(settings)
    vectors = PostgresTestCaseEmbeddingStore(settings)
    try:
        await jobs.initialize()
        payload = EmbeddingTask.model_validate(_task_payload()).model_dump(mode="json")
        case_id, version_id, project_id = (str(uuid4()) for _ in range(3))
        payload.update(source_id=version_id,case_id=case_id,case_version_id=version_id,project_id=project_id)
        case = _case(active_version_id=version_id).model_copy(update={"id":case_id,"project_id":project_id})
        version = _version().model_copy(update={"id":version_id,"case_id":case_id})
        db = settings.database
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {db.postgres_test_case_table} (id UUID PRIMARY KEY,project_id UUID,lifecycle_status TEXT,active_version_id UUID,record JSONB)")
            cur.execute(f"CREATE TABLE {db.postgres_test_case_version_table} (id UUID PRIMARY KEY,case_id UUID,content_hash TEXT,record JSONB)")
            cur.execute(f"INSERT INTO {db.postgres_test_case_table} VALUES (%s,%s,'active',%s,%s::jsonb)",
                (case_id,project_id,version_id,case.model_dump_json()))
            cur.execute(f"INSERT INTO {db.postgres_test_case_version_table} VALUES (%s,%s,%s,%s::jsonb)",
                (version_id,case_id,version.content_hash,version.model_dump_json()))
            assert jobs.insert_job(cur, payload, table_name=jobs._table)
        await vectors.initialize()
        yield SimpleNamespace(settings=settings, jobs=jobs, payload=payload, vectors=vectors)
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in (vectors._table,vectors._version_table,vectors._case_table,jobs._table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")


def fresh_handler(h, endpoint):
    runtime = EmbeddingRuntimeService(settings=h.settings, model_config_store=SimpleNamespace(
        get_for_application=lambda _application: endpoint.config), redis_client=_FakeRedis(), cache_size=0)
    cases, vectors = PostgresTestCaseStore(h.settings), PostgresTestCaseEmbeddingStore(h.settings)
    # Spies retain deliberate fault injection and request assertions; default
    # execution now reaches the real source reader, vector UPSERT and proof.
    cases.get_case = AsyncMock(wraps=cases.get_case)
    cases.get_version = AsyncMock(wraps=cases.get_version)
    vectors.upsert = AsyncMock(wraps=vectors.upsert)
    service = EmbeddingService(case_store=cases, embedding_store=vectors, embedding_runtime=runtime)
    return EmbeddingTaskHandler(service, PostgresEmbeddingJobStore(h.settings), worker_id="embedding-worker")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_unknown_job_is_not_resent_on_queue_redelivery(embedding_job, transport):
    h = embedding_job
    with embedding_endpoint(transport) as endpoint:
        with pytest.raises(ProviderClientError):
            await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 1
        endpoint.state.outcome = 200
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 1, "job retry resent an unknown physical provider request"
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.attempts == 1
        assert job.recovery_phase == "embedding" and job.last_error_type == "ProviderClientError"


def row(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT to_jsonb(original) AS record FROM {h.jobs._table} original WHERE task_id=%s", (h.payload["task_id"],))
        return cur.fetchone()["record"]


def expire(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE task_id=%s", (h.payload["task_id"],))


async def progress(h, claim, phase):
    return await h.jobs.progress(claim.task_id, worker_id=claim.worker_id, expected_attempt=claim.attempts,
        status=phase, embedding_version="fixture-v1" if phase != "embedding" else None,
        embedding_dimension=2 if phase != "embedding" else None)


async def complete(h, claim, status="completed"):
    job = await h.jobs.get(claim.task_id)
    response = job.provider_operation.response if job.provider_operation is not None else None
    return await h.jobs.complete(claim.task_id, worker_id=claim.worker_id, expected_attempt=claim.attempts,
        status=status, embedding_version=response.embedding_version if response is not None else "fixture-v1",
        embedding_dimension=response.stored_dimension if response is not None else 2, redis_key=None)


@pytest.mark.asyncio
async def test_pre_send_failure_can_retry_without_multiplying_provider_send(embedding_job):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        first = fresh_handler(h, endpoint)
        first._service._cases.get_case.side_effect = ConnectionError("private pre-send read failure")
        with pytest.raises(ConnectionError):
            await first(QueuedTask("1-0", h.payload))
        failed = await h.jobs.get(h.payload["task_id"])
        assert failed.status == "retryable" and failed.recovery_phase is None
        assert len(endpoint.requests) == 0
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        completed = await h.jobs.get(h.payload["task_id"])
        assert completed.status == "completed" and completed.attempts == 2
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_same_worker_id_old_attempt_cannot_progress_complete_or_fail_new_claim(embedding_job):
    h = embedding_job
    original = await h.jobs.begin(h.payload["task_id"], worker_id="same-worker")
    expire(h)
    current = await h.jobs.begin(h.payload["task_id"], worker_id="same-worker")
    assert original.attempts == 1 and current.attempts == 2
    before = row(h)
    assert not await progress(h, original, "embedding")
    assert not await complete(h, original, "superseded")
    assert not await h.jobs.fail(original.task_id, worker_id=original.worker_id,
        expected_attempt=original.attempts, error_type="StaleFailure")
    assert row(h) == before
    assert await progress(h, current, "embedding")
    assert not await progress(h, current, "embedding"), "one claim admitted a second invocation"
    assert not await complete(h, current), "completed without persisted phase"
    assert await progress(h, current, "persisted")
    unproven = row(h)
    with pytest.raises(ValueError, match="application"):
        await complete(h, current)
    assert row(h) == unproven and unproven["completed_at"] is None


@pytest.mark.asyncio
async def test_concurrent_first_claim_has_one_execution_attempt(embedding_job):
    h = embedding_job
    claims = await asyncio.gather(*(h.jobs.begin(h.payload["task_id"], worker_id=f"worker-{i}") for i in range(3)))
    assert sum(claim is not None for claim in claims) == 1
    assert (await h.jobs.get(h.payload["task_id"])).attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["embedding", "persisted", "replicating"])
async def test_expired_effect_phase_requires_reconciliation_without_new_attempt(embedding_job, phase):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    for status in ("embedding", "persisted", "replicating"):
        assert await progress(h, claim, status)
        if status == phase:
            break
    expire(h)
    assert await h.jobs.begin(claim.task_id, worker_id="worker-2") is None
    required = await h.jobs.get(claim.task_id)
    assert required.status == "recovery_required" and required.recovery_phase == phase and required.attempts == 1
    before = row(h)
    assert not await progress(h, claim, "replicating")
    assert not await complete(h, claim)
    assert not await h.jobs.fail(claim.task_id, worker_id=claim.worker_id,
        expected_attempt=claim.attempts, error_type="LateFailure")
    assert await h.jobs.begin(claim.task_id, worker_id="worker-2") is None
    assert row(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["embedding", "persisted", "replicating"])
async def test_failure_retains_original_effect_phase_and_error(embedding_job, phase):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    for status in ("embedding", "persisted", "replicating"):
        assert await progress(h, claim, status)
        if status == phase:
            break
    assert await h.jobs.fail(claim.task_id, worker_id=claim.worker_id, expected_attempt=claim.attempts, error_type="FixtureFailure")
    required = await h.jobs.get(claim.task_id)
    assert required.status == "recovery_required" and required.recovery_phase == phase
    assert required.last_error_type == "FixtureFailure" and required.completed_at is None
    if phase != "embedding":
        assert required.embedding_version == "fixture-v1" and required.embedding_dimension == 2


@pytest.mark.asyncio
async def test_legacy_failed_job_is_not_a_proof_of_no_provider_effect(embedding_job):
    h = embedding_job
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN recovery_phase")
        cur.execute(f"UPDATE {h.jobs._table} SET status='failed',attempts=1,last_error_type='LegacyFailure' WHERE task_id=%s", (h.payload["task_id"],))
    before = row(h)
    await h.jobs.initialize()
    await h.jobs.initialize()
    migrated = row(h)
    assert {key: value for key, value in migrated.items() if key != "recovery_phase"} == before
    assert await h.jobs.begin(h.payload["task_id"], worker_id="worker-2") is None
    after = row(h)
    assert after["status"] == "recovery_required" and after["recovery_phase"] == "failed"
    assert after["attempts"] == 1 and after["last_error_type"] == "LegacyFailure"
    changed = {"status", "recovery_phase", "updated_at"}
    assert {k: v for k, v in after.items() if k not in changed} == {k: v for k, v in migrated.items() if k not in changed}


def producer(settings_data, config_data, payload, window, entered):
    async def run():
        h = SimpleNamespace(settings=Settings.model_validate(settings_data), payload=payload)
        endpoint = SimpleNamespace(config=ModelConfigRecord.model_validate(config_data))
        handler = fresh_handler(h, endpoint)
        original_begin = handler._jobs.begin

        async def pause(*_args, **_kwargs):
            entered.set()
            await asyncio.Event().wait()

        if window == "claimed":
            async def begin(*args, **kwargs):
                await original_begin(*args, **kwargs)
                await pause()
            handler._jobs.begin = begin
        else:
            handler._jobs.fail = pause
        await handler(QueuedTask("1-0", payload))
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["claimed", "after_http_error"])
async def test_independent_producer_kill_distinguishes_unsent_and_unknown(embedding_job, window):
    h = embedding_job
    with embedding_endpoint("openai") as endpoint:
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        process = ctx.Process(target=producer, args=(h.settings.model_dump(mode="json"),
            endpoint.config.model_dump(mode="json"), h.payload, window, entered))
        process.start()
        try:
            assert await asyncio.to_thread(entered.wait, 25), f"producer did not enter {window}; exit={process.exitcode}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert not process.is_alive()
        assert len(endpoint.requests) == (0 if window == "claimed" else 1)
        expire(h)
        endpoint.state.outcome = 200
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        current = await h.jobs.get(h.payload["task_id"])
        assert len(endpoint.requests) == 1
        assert current.status == ("completed" if window == "claimed" else "recovery_required")
        assert current.attempts == (2 if window == "claimed" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["progress", "complete", "fail"])
async def test_waiting_row_lock_does_not_extend_an_expired_execution_right(embedding_job, mutation):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    if mutation == "complete":
        from tests.test_case_embedding_application import prepared_application
        with embedding_endpoint("openai", outcome=200) as endpoint:
            execution, record = await prepared_application(h, endpoint, claim=claim)
            await h.vectors.upsert(record, execution=execution)
        assert await progress(h, claim, "persisted")
    else:
        assert await progress(h, claim, "embedding") and await progress(h, claim, "persisted")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '2 seconds' WHERE task_id=%s", (claim.task_id,))
    before = row(h)
    with postgres_connect(h.settings) as held, held.cursor() as lock:
        lock.execute(f"SELECT task_id FROM {h.jobs._table} WHERE task_id=%s FOR UPDATE", (claim.task_id,))
        action = (progress(h, claim, "replicating") if mutation == "progress" else complete(h, claim)
            if mutation == "complete" else h.jobs.fail(claim.task_id, worker_id=claim.worker_id,
                expected_attempt=claim.attempts, error_type="ExpiredFailure"))
        pending = asyncio.create_task(action)
        deadline = monotonic() + 5
        while True:
            with postgres_connect(h.settings) as observer, observer.cursor() as cur:
                cur.execute("SELECT count(*) AS total FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE %s", (f"%{h.jobs._table}%",))
                blocked = cur.fetchone()["total"]
            if blocked:
                break
            assert monotonic() < deadline, "job mutation did not wait for the held row lock"
            await asyncio.sleep(.02)
        lock.execute("SELECT pg_sleep(2.1)")
    assert not await asyncio.wait_for(pending, 5)
    assert row(h) == before


@pytest.mark.asyncio
async def test_recovery_log_renders_original_phase_and_attempt_without_content(embedding_job, caplog):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    assert await progress(h, claim, "embedding")
    expire(h)
    assert await h.jobs.begin(claim.task_id, worker_id="worker-2") is None
    record = next(value for value in caplog.records if value.message == "embedding_job_recovery_required")
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
    assert diagnostics["previous_status"] == "embedding" and diagnostics["execution_attempt"] == 1
    assert diagnostics["automatic_replay"] is False
    assert "must-not-leak" not in rendered and "content_hash" not in rendered


@pytest.mark.asyncio
async def test_legacy_claim_with_prior_attempts_is_not_an_unsent_proof(embedding_job):
    h = embedding_job
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN IF EXISTS execution_protocol_version")
        cur.execute(f"UPDATE {h.jobs._table} SET status='claimed',attempts=3,worker_id='legacy-worker',lease_expires_at=clock_timestamp()-interval '1 second' WHERE task_id=%s", (h.payload["task_id"],))
    await h.jobs.initialize()
    assert await h.jobs.begin(h.payload["task_id"], worker_id="current-worker") is None
    assert (await h.jobs.get(h.payload["task_id"])).status == "recovery_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_real_redis_retry_acks_reconciliation_without_looping_or_success(embedding_job, transport):
    if os.getenv("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires real Redis Streams")
    h = embedding_job
    stream = "qa:test:embedding-recovery:" + uuid4().hex
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=stream, group="embedding-recovery", retention_seconds=0)
    try:
        await queue.connect()
        await queue.enqueue(h.payload)
        with embedding_endpoint(transport) as endpoint:
            first = RedisTaskWorker(queue, consumer="embedding-1", handler=fresh_handler(h, endpoint),
                block_ms=5, reclaim_idle_ms=1000, retry_base_ms=1, retry_max_ms=1)
            assert await first.run_once() == 0
            assert len(endpoint.requests) == 1
            before = row(h)
            assert before["status"] == "recovery_required" and before["completed_at"] is None
            endpoint.state.outcome = 200
            await asyncio.sleep(.02)
            second = RedisTaskWorker(queue, consumer="embedding-2", handler=fresh_handler(h, endpoint),
                block_ms=5, reclaim_idle_ms=1000, retry_base_ms=1, retry_max_ms=1)
            assert await second.run_once() == 1  # Transport ACK, not domain success.
            assert row(h) == before and len(endpoint.requests) == 1
            assert await queue._client.xlen(stream) == 2
            assert (await queue._client.xpending(stream, queue.group))["pending"] == 0
            assert not await queue._client.exists(stream + ":dead_letter")
    finally:
        assert stream.startswith("qa:test:embedding-recovery:")
        if queue._client is not None:
            await queue._client.delete(stream, stream + ":dead_letter")
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["source_id", "project_id", "content_hash"])
async def test_delivery_source_drift_is_rejected_before_any_http_request(embedding_job, field):
    h = embedding_job
    payload = {**h.payload, field: "b" * 64 if field == "content_hash" else "different-source"}
    with embedding_endpoint("openai", outcome=200) as endpoint:
        with pytest.raises(ValueError, match="durable original job"):
            await fresh_handler(h, endpoint)(QueuedTask("1-0", payload))
        assert len(endpoint.requests) == 0
        current = await h.jobs.get(h.payload["task_id"])
        assert current.source_id == h.payload["source_id"] and current.project_id == h.payload["project_id"]
        assert current.content_hash == h.payload["content_hash"] and current.status == "retryable"


@pytest.mark.asyncio
async def test_superseded_job_finishes_once_without_http_request(embedding_job):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
        await handler(QueuedTask("1-0", h.payload))
        assert (await h.jobs.get(h.payload["task_id"])).status == "superseded"
        before = row(h)
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert row(h) == before and len(endpoint.requests) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("column,value", [("status", "future-phase"), ("execution_protocol_version", 2)])
async def test_unknown_execution_format_does_not_mutate_job_or_gain_a_claim(embedding_job, column, value):
    h = embedding_job
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET {column}=%s WHERE task_id=%s", (value, h.payload["task_id"]))
    before = row(h)
    with pytest.raises(ValueError, match="format is not supported"):
        await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    assert row(h) == before


@pytest.mark.asyncio
async def test_actual_cancel_after_http_keeps_unknown_phase_and_does_not_replay(embedding_job):
    h = embedding_job
    with embedding_endpoint("openai") as endpoint:
        handler = fresh_handler(h, endpoint)
        original_embed = handler._service._embedding.embed_texts
        observed = asyncio.Event()

        async def pause_after_original_response(*args, **kwargs):
            try:
                return await original_embed(*args, **kwargs)
            finally:
                observed.set()
                await asyncio.Event().wait()

        handler._service._embedding.embed_texts = pause_after_original_response
        execution = asyncio.create_task(handler(QueuedTask("1-0", h.payload)))
        try:
            await asyncio.wait_for(observed.wait(), 10)
        finally:
            execution.cancel()
        with pytest.raises(asyncio.CancelledError):
            await execution
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "embedding"
        assert job.last_error_type == "CancelledError" and job.completed_at is None
        before = row(h)
        endpoint.state.outcome = 200
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 1 and row(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["progress", "complete", "fail"])
async def test_protocol_change_revokes_original_claim_mutation_right(embedding_job, mutation):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET execution_protocol_version=2 WHERE task_id=%s", (claim.task_id,))
    before = row(h)
    result = (await progress(h, claim, "embedding") if mutation == "progress" else await complete(h, claim, "superseded")
        if mutation == "complete" else await h.jobs.fail(claim.task_id, worker_id=claim.worker_id,
            expected_attempt=claim.attempts, error_type="OldProtocolFailure"))
    assert not result, "original callback mutated a job using an unsupported execution protocol"
    assert row(h) == before
