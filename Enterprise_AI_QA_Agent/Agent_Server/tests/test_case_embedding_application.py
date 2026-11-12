"""Real case/source/vector/job SQL share one fenced application transaction."""
from __future__ import annotations

import json
import asyncio
from dataclasses import replace
import multiprocessing
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.test_cases.case_store import PostgresTestCaseStore as PostgresCaseStore
from src.application.test_cases.embedding_service import TestCaseEmbeddingService as EmbeddingService
from src.application.test_cases.embedding_execution import CaseEmbeddingExecution
from src.infrastructure.postgres_test_case_embedding_store import TestCaseEmbeddingWrite as VectorWrite
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.embedding_task_handler import EmbeddingTaskHandler
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from tests.test_embedding_job_recovery import embedding_job, expire
from tests.test_embedding_runtime_cache import _FakeRedis
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_test_case_embedding_pipeline import _case, _version
from src.schemas.framework_approval import approval_value_hash
from tests.test_embedding_job_recovery import row as job_row
from src.core.config import Settings
from src.schemas.model_config import ModelConfigRecord
from src.infrastructure.redis_vector_store import RedisVectorStore
import os


@pytest_asyncio.fixture
async def case_vector_job(embedding_job):
    h = embedding_job
    suffix = uuid4().hex[:12]
    h.settings.database.postgres_test_case_table = "case_apply_case_" + suffix
    h.settings.database.postgres_test_case_version_table = "case_apply_version_" + suffix
    h.settings.database.postgres_test_case_embedding_table = "case_apply_vector_" + suffix
    case_id, version_id, project_id = (str(uuid4()) for _ in range(3))
    case = _case(active_version_id=version_id).model_copy(update={"id": case_id, "project_id": project_id})
    version = _version().model_copy(update={"id": version_id, "case_id": case_id})
    h.payload.update(source_id=version_id, case_id=case_id, case_version_id=version_id, project_id=project_id)
    db = h.settings.database
    h.vectors = VectorStore(h.settings)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {db.postgres_test_case_table} (id UUID PRIMARY KEY,project_id UUID,lifecycle_status TEXT,active_version_id UUID,record JSONB)")
            cur.execute(f"CREATE TABLE {db.postgres_test_case_version_table} (id UUID PRIMARY KEY,case_id UUID,content_hash TEXT,record JSONB)")
            cur.execute(f"INSERT INTO {db.postgres_test_case_table} VALUES (%s,%s,'active',%s,%s::jsonb)",
                (case_id, project_id, version_id, case.model_dump_json()))
            cur.execute(f"INSERT INTO {db.postgres_test_case_version_table} VALUES (%s,%s,%s,%s::jsonb)",
                (version_id, case_id, version.content_hash, version.model_dump_json()))
            cur.execute(f"UPDATE {h.jobs._table} SET source_id=%s,case_id=%s,case_version_id=%s,project_id=%s WHERE task_id=%s",
                (version_id, case_id, version_id, project_id, h.payload["task_id"]))
        await h.vectors.initialize()
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for name in (db.postgres_test_case_embedding_table, db.postgres_test_case_version_table, db.postgres_test_case_table):
                cur.execute(f"DROP TABLE IF EXISTS {name}")


def handler(h, endpoint):
    runtime = EmbeddingRuntimeService(settings=h.settings, model_config_store=SimpleNamespace(
        get_for_application=lambda _application: endpoint.config), redis_client=_FakeRedis(), cache_size=0)
    service = EmbeddingService(case_store=PostgresCaseStore(h.settings), embedding_store=h.vectors,
        embedding_runtime=runtime)
    return EmbeddingTaskHandler(service, PostgresEmbeddingJobStore(h.settings), worker_id="case-vector-worker")


def vector_rows(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT to_jsonb(original) AS record FROM {h.vectors._table} original ORDER BY 1")
        return cur.fetchall()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_expired_owner_does_not_commit_case_vector(case_vector_job, transport):
    h = case_vector_job
    with embedding_endpoint(transport, outcome=200) as endpoint:
        worker = handler(h, endpoint)
        save = worker._jobs.record_provider_outcome
        async def save_then_expire(operation):
            await save(operation)
            expire(h)
        worker._jobs.record_provider_outcome = save_then_expire
        with pytest.raises(RuntimeError):
            await worker(QueuedTask("1-0", h.payload))
        assert vector_rows(h) == [], "expired owner committed a case vector before progress rejected it"
        job = await h.jobs.get(h.payload["task_id"])
        assert job.provider_operation.status == "completed" and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_vector_commit_has_a_matching_atomic_application_proof(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        rows = vector_rows(h)
        assert len(rows) == 1 and rows[0]["record"]["embedding"] == "[1,0]"
        job = await h.jobs.get(h.payload["task_id"])
        proof = job.vector_application
        assert proof.operation_id == job.provider_operation.operation_id
        assert proof.row_sha256 and proof.applied_at and job.status == "completed"
        assert proof.row_sha256 == approval_value_hash(rows[0]["record"])


async def prepared_application(h, endpoint):
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="direct-application")
    execution = CaseEmbeddingExecution(h.jobs, claim)
    service = handler(h, endpoint)._service
    case = await service._cases.get_case(h.payload["case_id"])
    version = await service._cases.get_version(h.payload["case_version_id"])
    execution.require_source(case, version)
    await execution.embed(service._embedding, service._embedding_text(case, version),
        environment=service._environment(version.test_data), mode_key=case.mode_key)
    operation = (await h.jobs.get(claim.task_id)).provider_operation
    return execution, VectorWrite.from_operation(operation)


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["before_proof", "commit_ack"])
async def test_vector_and_proof_commit_together_and_ack_loss_does_not_replay(case_vector_job, window, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = handler(h, endpoint)
        if window == "before_proof":
            def fail_proof(*_args, **_kwargs):
                raise ConnectionError("injected proof write interruption")
            monkeypatch.setattr(h.vectors._application, "record_applied", fail_proof)
        else:
            upsert = h.vectors._upsert_sync
            def lose_ack(*args, **kwargs):
                upsert(*args, **kwargs)
                raise ConnectionError("injected commit ACK interruption")
            monkeypatch.setattr(h.vectors, "_upsert_sync", lose_ack)
        with pytest.raises(ConnectionError):
            await worker(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.provider_operation.status == "completed" and job.status == "recovery_required"
        assert len(vector_rows(h)) == (1 if window == "commit_ack" else 0)
        assert (job.vector_application is not None) == (window == "commit_ack")
        before = (job_row(h), vector_rows(h))
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert (job_row(h), vector_rows(h)) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_lease_expiring_after_upsert_rolls_back_vector_and_proof(case_vector_job, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '2 seconds' WHERE task_id=%s", (execution.claim.task_id,))
        before = job_row(h)
        applied = h.vectors._application.record_applied
        def wait_past_expiry(cur, *args):
            cur.execute("SELECT pg_sleep(2.1)")
            return applied(cur, *args)
        monkeypatch.setattr(h.vectors._application, "record_applied", wait_past_expiry)
        with pytest.raises(RuntimeError, match="expired before vector commit"):
            await h.vectors.upsert(record, execution=execution)
        assert vector_rows(h) == [] and job_row(h) == before


@pytest.mark.asyncio
async def test_waiting_source_lock_rechecks_expired_claim(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '2 seconds' WHERE task_id=%s", (execution.claim.task_id,))
        before = job_row(h)
        with postgres_connect(h.settings) as held, held.cursor() as cur:
            cur.execute(f"SELECT id FROM {h.vectors._case_table} WHERE id=%s FOR UPDATE", (record.case_id,))
            pending = asyncio.create_task(h.vectors.upsert(record, execution=execution))
            deadline = monotonic() + 5
            while True:
                with postgres_connect(h.settings) as observer, observer.cursor() as probe:
                    probe.execute("SELECT count(*) AS total FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE %s", (f"%{h.vectors._case_table}%",))
                    if probe.fetchone()["total"]:
                        break
                assert monotonic() < deadline, "application did not wait on the held source lock"
                await asyncio.sleep(.02)
            cur.execute("SELECT pg_sleep(2.1)")
        with pytest.raises(RuntimeError, match="current original claim"):
            await asyncio.wait_for(pending, 5)
        assert job_row(h) == before and vector_rows(h) == []


@pytest.mark.asyncio
async def test_duplicate_and_concurrent_application_preserve_full_original_row(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await asyncio.gather(*(h.vectors.upsert(record, execution=execution) for _ in range(2)))
        before = (job_row(h), vector_rows(h))
        restarted = VectorStore(h.settings)
        await restarted.upsert(record, execution=execution)
        assert (job_row(h), vector_rows(h)) == before and len(endpoint.requests) == 1
        assert (await h.jobs.get(execution.claim.task_id)).vector_application.row_sha256 == approval_value_hash(before[1][0]["record"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["content", "project", "vector", "model", "environment"])
async def test_altered_write_cannot_be_applied_under_an_original_receipt(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        updates = {"content": {"content": "different text"}, "project": {"project_id": str(uuid4())},
            "vector": {"embedding": [0.0, 1.0]}, "model": {"embedding_model_id": "other-model"},
            "environment": {"environment": "other-environment"}}[change]
        before = job_row(h)
        with pytest.raises(ValueError, match="original request and response"):
            await h.vectors.upsert(replace(record, **updates), execution=execution)
        assert job_row(h) == before and vector_rows(h) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["title", "environment", "active", "index"])
async def test_current_source_is_compared_to_frozen_request_under_row_locks(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "title":
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"changed title\"')")
            elif change == "environment":
                cur.execute(f"UPDATE {h.vectors._version_table} SET record=jsonb_set(record,'{{test_data,environment}}','\"changed environment\"')")
            elif change == "active":
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
            else:
                cur.execute(f"UPDATE {h.vectors._version_table} SET content_hash=%s", ("b" * 64,))
        before = job_row(h)
        with pytest.raises(ValueError):
            await h.vectors.upsert(record, execution=execution)
        assert job_row(h) == before and vector_rows(h) == []


@pytest.mark.asyncio
async def test_nonprojected_secret_values_do_not_invalidate_the_frozen_projection(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.vectors._version_table} SET record=jsonb_set(record,'{{test_data,password}}','\"changed private value\"')")
        await h.vectors.upsert(record, execution=execution)
        assert len(vector_rows(h)) == 1 and (await h.jobs.get(execution.claim.task_id)).vector_application is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["vector", "metadata", "missing", "proof_target"])
async def test_applied_row_or_proof_drift_is_rejected_without_overwrite(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "vector":
                cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            elif change == "metadata":
                cur.execute(f"UPDATE {h.vectors._table} SET environment='changed environment'")
            elif change == "missing":
                cur.execute(f"DELETE FROM {h.vectors._table}")
            else:
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{vector_table}}','\"other_table\"')")
        before = (job_row(h), vector_rows(h))
        with pytest.raises(ValueError, match="original proof"):
            await h.vectors.upsert(record, execution=execution)
        assert (job_row(h), vector_rows(h)) == before


def application_producer(settings_data, payload, config_data, window, entered):
    async def run():
        settings = Settings.model_validate(settings_data)
        h = SimpleNamespace(settings=settings, payload=payload, vectors=VectorStore(settings))
        worker = handler(h, SimpleNamespace(config=ModelConfigRecord.model_validate(config_data)))
        async def pause():
            entered.set()
            await asyncio.Event().wait()
        upsert = h.vectors.upsert
        if window == "sql_before_proof":
            def block(*_args):
                entered.set()
                import threading
                threading.Event().wait()
            h.vectors._application.record_applied = block
        else:
            async def pause_at_write(*args, **kwargs):
                if window == "committed":
                    await upsert(*args, **kwargs)
                await pause()
            h.vectors.upsert = pause_at_write
        await worker(QueuedTask("1-0", payload))
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["response_saved", "sql_before_proof", "committed"])
async def test_independent_process_kill_preserves_atomic_vector_proof_boundary(case_vector_job, window):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        process = ctx.Process(target=application_producer, args=(h.settings.model_dump(mode="json"), h.payload,
            endpoint.config.model_dump(mode="json"), window, entered))
        process.start()
        try:
            assert await asyncio.to_thread(entered.wait, 25), f"producer did not enter {window}; exit={process.exitcode}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert not process.is_alive() and len(endpoint.requests) == 1
        job = await h.jobs.get(h.payload["task_id"])
        assert job.provider_operation.status == "completed"
        assert len(vector_rows(h)) == (1 if window == "committed" else 0)
        assert (job.vector_application is not None) == (window == "committed")
        expire(h)
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = (job_row(h), vector_rows(h))
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert (job_row(h), vector_rows(h)) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["vector", "environment"])
async def test_application_proof_does_not_bless_an_altered_database_postimage(case_vector_job, change):
    h = case_vector_job
    function = "case_apply_mutation_" + uuid4().hex[:12]
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        before = job_row(h)
        assignment = "NEW.embedding='[0,1]'::vector;" if change == "vector" else "NEW.environment='altered by trigger';"
        try:
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {assignment} RETURN NEW; END $$")
                cur.execute(f"CREATE TRIGGER mutate_postimage BEFORE INSERT OR UPDATE ON {h.vectors._table} FOR EACH ROW EXECUTE FUNCTION {function}()")
            with pytest.raises(ValueError, match="postimage"):
                await h.vectors.upsert(record, execution=execution)
            assert job_row(h) == before and vector_rows(h) == []
        finally:
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"DROP TRIGGER IF EXISTS mutate_postimage ON {h.vectors._table}")
                cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["schema", "operation", "digest"])
async def test_bad_application_original_is_refused_without_private_payload(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        path, value = {"schema": ("{schema_version}", True), "operation": ("{operation_id}", "other-operation"),
            "digest": ("{operation_sha256}", "0" * 64)}[change]
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,%s,%s::jsonb)", (path, json.dumps(value)))
        before = (job_row(h), vector_rows(h))
        with pytest.raises(ValueError, match="evidence is invalid") as failure:
            await h.jobs.get(execution.claim.task_id)
        assert "Valid login" not in str(failure.value) and "[1,0]" not in str(failure.value)
        assert (job_row(h), vector_rows(h)) == before


@pytest.mark.asyncio
async def test_real_redis_projection_follows_committed_case_vector_and_proof(case_vector_job):
    if os.getenv("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires real Redis vector service")
    h = case_vector_job
    suffix = uuid4().hex
    class IsolatedRedis(RedisVectorStore):
        def index_name(self, entity, version):
            return f"qa:test:case-application:{suffix}:index:{entity}:{version}"
        def prefix(self, entity, version):
            return f"qa:test:case-application:{suffix}:doc:{entity}:{version}:"
    redis = IsolatedRedis(h.settings.database.redis_url)
    index = None
    try:
        await redis.connect()
        with embedding_endpoint("openai", outcome=200) as endpoint:
            worker = handler(h, endpoint)
            worker._service._redis = redis
            await worker(QueuedTask("1-0", h.payload))
            job = await h.jobs.get(h.payload["task_id"])
            index = redis.index_name("test_case", job.embedding_version)
            key = redis.prefix("test_case", job.embedding_version) + h.payload["case_version_id"]
            doc = await redis._client.hgetall(key)
            assert doc[b"embedding"] == redis.pack_vector(job.provider_operation.response.vectors[0])
            assert doc[b"project_id"].decode() == h.payload["project_id"]
            assert job.redis_key == key and job.status == "completed" and len(endpoint.requests) == 1
            assert job.vector_application.row_sha256 == approval_value_hash(vector_rows(h)[0]["record"])
            before = (job_row(h), vector_rows(h), doc)
            await worker(QueuedTask("1-0", h.payload))
            assert (job_row(h), vector_rows(h), await redis._client.hgetall(key)) == before
            assert len(endpoint.requests) == 1
    finally:
        if redis._client is not None:
            indexes = set(await redis._client.execute_command("FT._LIST"))
            if index is not None and (index in indexes or index.encode() in indexes):
                await redis._client.execute_command("FT.DROPINDEX", index, "DD")
            keys = [key async for key in redis._client.scan_iter(match=f"qa:test:case-application:{suffix}:*")]
            if keys:
                await redis._client.delete(*keys)
        await redis.close()
