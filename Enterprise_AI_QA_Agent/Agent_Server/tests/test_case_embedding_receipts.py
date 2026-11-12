"""Case embedding provider evidence survives failure of the downstream writer."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import multiprocessing
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.infrastructure.redis_task_queue import QueuedTask
from src.application.context.embedding_runtime_service import EmbeddingBatchResult, EmbeddingConfigurationUnavailable
from dataclasses import replace
from src.application.model_clients.base import ProviderClientError
from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.schemas.model_config import ModelConfigRecord
from tests.test_embedding_job_recovery import embedding_job, fresh_handler, row, expire
from tests.test_embedding_sdk_attempts import embedding_endpoint
from src.schemas.case_embedding_operation import CaseEmbeddingOperation, CaseEmbeddingRequest, CaseEmbeddingResponse
import src.runtime.postgres_embedding_job_store as job_module


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_response_is_durable_before_case_vector_writer(embedding_job, transport):
    h = embedding_job
    with embedding_endpoint(transport, outcome=200) as endpoint:
        first = fresh_handler(h, endpoint)
        first._service._store.upsert = AsyncMock(side_effect=ConnectionError("vector writer interrupted"))
        with pytest.raises(ConnectionError):
            await first(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 1
        job = await h.jobs.get(h.payload["task_id"])
        operation = job.provider_operation
        assert operation.status == "completed" and operation.response.vectors == [[1.0, 0.0]]
        assert operation.request.content == first._service._store.upsert.await_args.args[0].content
        assert operation.task_id == job.task_id and operation.content_hash == job.content_hash
        endpoint.state.outcome = 500
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 1
        assert (await h.jobs.get(job.task_id)).provider_operation == operation


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_frozen_request_exists_before_sdk_and_config_is_resolved_once(embedding_job, transport):
    h = embedding_job
    with embedding_endpoint(transport, outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        config_store = handler._service._embedding._model_config_store
        selection_count = 0
        def select(_application):
            nonlocal selection_count
            selection_count += 1
            assert selection_count == 1
            return endpoint.config
        config_store.get_for_application = select
        embed = handler._service._embedding.embed_texts
        observed = []
        async def inspect_before_send(texts, **kwargs):
            operation = (await h.jobs.get(h.payload["task_id"])).provider_operation
            assert operation.status == "invoking" and not endpoint.requests
            assert operation.request.content == texts[0] and kwargs["config"].model_id == operation.request.model_id
            assert kwargs["use_cache"] is True and operation.request.use_cache is True
            serialized = operation.model_dump_json()
            assert "fixture-local-http-only" not in serialized and "must-not-leak" not in serialized
            observed.append(operation)
            endpoint.config.model_id = "future-selection"
            return await embed(texts, **kwargs)
        handler._service._embedding.embed_texts = inspect_before_send
        await handler(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "completed" and len(observed) == 1
        assert job.provider_operation.request == observed[0].request
        assert job.provider_operation.response.model_id == "fixture-embedding"
        if transport == "openai":
            assert endpoint.requests[0]["body"]["input"] == [observed[0].request.content]
        else:
            assert endpoint.requests[0]["body"]["requests"][0]["content"]["parts"][0]["text"] == observed[0].request.content


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", [500, "disconnect"])
async def test_unknown_response_is_durable_and_does_not_grant_replay(embedding_job, outcome):
    h = embedding_job
    with embedding_endpoint("openai", outcome=outcome) as endpoint:
        with pytest.raises(ProviderClientError):
            await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.provider_operation.status == "unknown"
        assert job.provider_operation.response is None and job.provider_operation.error_type == "ProviderClientError"
        before = row(h)
        endpoint.state.outcome = 200
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert row(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["prepare_ack", "response_ack", "response_sql"])
async def test_receipt_commit_or_ack_failure_never_resends_or_calls_writer(embedding_job, window, monkeypatch):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        writer = handler._service._store.upsert
        method = "_prepare_provider_operation_sync" if window == "prepare_ack" else "_record_provider_outcome_sync"
        original = getattr(handler._jobs, method)
        def interrupt(*args, **kwargs):
            if window != "response_sql":
                original(*args, **kwargs)
            raise ConnectionError("injected receipt commit or ACK interruption")
        monkeypatch.setattr(handler._jobs, method, interrupt)
        with pytest.raises(ConnectionError):
            await handler(QueuedTask("1-0", h.payload))
        writer.assert_not_awaited()
        job = await h.jobs.get(h.payload["task_id"])
        assert job.provider_operation.status == ("completed" if window == "response_ack" else "invoking")
        assert job.status == "recovery_required"
        before = row(h)
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert row(h) == before and len(endpoint.requests) == (0 if window == "prepare_ack" else 1)


async def saved_invoking(h, endpoint, monkeypatch):
    handler = fresh_handler(h, endpoint)
    def refuse_record(*_args, **_kwargs):
        raise ConnectionError("injected response persistence unavailable")
    monkeypatch.setattr(handler._jobs, "_record_provider_outcome_sync", refuse_record)
    with pytest.raises(ConnectionError):
        await handler(QueuedTask("1-0", h.payload))
    return (await h.jobs.get(h.payload["task_id"])).provider_operation


def completed_outcome(operation):
    request = operation.request
    response = CaseEmbeddingResponse(vectors=[[1.0, 0.0]], model_name=request.model_name,
        provider=request.provider, model_key=request.model_key, model_id=request.model_id,
        adapter="fixture-original", original_dimension=2, stored_dimension=2,
        latency_ms=1, normalized=True, embedding_version="fixture-v1")
    return operation.model_copy(update={"status": "completed", "response": response,
        "completed_at": datetime.now(timezone.utc)})


@pytest.mark.asyncio
async def test_original_late_response_only_changes_provider_observation(embedding_job, monkeypatch):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        operation = await saved_invoking(h, endpoint, monkeypatch)
        before = row(h)
        outcome = completed_outcome(operation)
        await h.jobs.record_provider_outcome(outcome)
        after = row(h)
        assert {key: value for key, value in before.items() if key != "provider_operation"} == {
            key: value for key, value in after.items() if key != "provider_operation"}
        assert (await h.jobs.get(operation.task_id)).provider_operation == outcome
        await h.jobs.record_provider_outcome(outcome)
        assert row(h) == after
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        assert row(h) == after and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["nonce", "source", "digest", "model", "overwrite"])
async def test_altered_outcome_cannot_replace_the_invoking_original(embedding_job, change, monkeypatch):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        operation = await saved_invoking(h, endpoint, monkeypatch)
        candidate = completed_outcome(operation)
        if change == "nonce":
            candidate = candidate.model_copy(update={"invocation_id": "different-nonce"})
        elif change == "source":
            candidate = candidate.model_copy(update={"project_id": "other-project"})
        elif change == "digest":
            candidate = candidate.model_copy(update={"request_sha256": "0" * 64})
        elif change == "model":
            candidate = candidate.model_copy(update={"response": candidate.response.model_copy(update={"model_id": "other-model"})})
        else:
            await h.jobs.record_provider_outcome(candidate)
            candidate = candidate.model_copy(update={"response": candidate.response.model_copy(update={"vectors": [[0.0, 1.0]]})})
        before = row(h)
        with pytest.raises((RuntimeError, ValueError)):
            await h.jobs.record_provider_outcome(candidate)
        assert row(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["schema", "source", "digest", "missing_version", "missing_scope"])
async def test_invalid_original_is_refused_without_exposing_private_request(embedding_job, change):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change.startswith("missing_"):
                key = "schema_version" if change == "missing_version" else "scope"
                cur.execute(f"UPDATE {h.jobs._table} SET provider_operation=provider_operation-%s WHERE task_id=%s", (key, h.payload["task_id"]))
            else:
                path, value = {"schema": ("{schema_version}", True), "source": ("{project_id}", "other-project"),
                    "digest": ("{request_sha256}", "0" * 64)}[change]
                cur.execute(f"UPDATE {h.jobs._table} SET provider_operation=jsonb_set(provider_operation,%s,%s::jsonb) WHERE task_id=%s",
                    (path, json.dumps(value), h.payload["task_id"]))
        before = row(h)
        with pytest.raises(ValueError, match="evidence is invalid") as error:
            await h.jobs.get(h.payload["task_id"])
        assert "Valid login" not in str(error.value) and "vectors" not in str(error.value)
        assert row(h) == before


def receipt_producer(settings_data, config_data, payload, window, entered):
    async def run():
        h = SimpleNamespace(settings=Settings.model_validate(settings_data), payload=payload)
        handler = fresh_handler(h, SimpleNamespace(config=ModelConfigRecord.model_validate(config_data)))
        async def pause():
            entered.set()
            await asyncio.Event().wait()
        if window == "invoking":
            original = handler._jobs.prepare_provider_operation
            async def prepare(*args, **kwargs):
                await original(*args, **kwargs)
                await pause()
            handler._jobs.prepare_provider_operation = prepare
        else:
            handler._service._store.upsert = lambda *_args, **_kwargs: pause()
        await handler(QueuedTask("1-0", payload))
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["invoking", "response"])
async def test_provider_receipt_survives_independent_producer_kill(embedding_job, window):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        process = ctx.Process(target=receipt_producer, args=(h.settings.model_dump(mode="json"),
            endpoint.config.model_dump(mode="json"), h.payload, window, entered))
        process.start()
        try:
            assert await asyncio.to_thread(entered.wait, 25), f"producer did not enter {window}; exit={process.exitcode}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert not process.is_alive()
        original = (await h.jobs.get(h.payload["task_id"])).provider_operation
        assert original.status == ("invoking" if window == "invoking" else "completed")
        expire(h)
        await fresh_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        current = await h.jobs.get(h.payload["task_id"])
        assert current.provider_operation == original and current.status == "recovery_required"
        assert len(endpoint.requests) == (0 if window == "invoking" else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["project", "source_version"])
async def test_loaded_source_identity_must_match_the_claim_before_invocation(embedding_job, change):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        cases = handler._service._cases
        if change == "project":
            loaded = await cases.get_case(h.payload["case_id"])
            cases.get_case.return_value = loaded.model_copy(update={"project_id": "other-project"})
        else:
            loaded = await cases.get_version(h.payload["case_version_id"])
            cases.get_version.return_value = loaded.model_copy(update={"version": 2})
        with pytest.raises(ValueError, match="source differs"):
            await handler(QueuedTask("1-0", h.payload))
        assert len(endpoint.requests) == 0
        assert (await h.jobs.get(h.payload["task_id"])).provider_operation is None


@pytest.mark.asyncio
async def test_vector_consumer_uses_the_saved_response_value(embedding_job):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        embed = handler._service._embedding.embed_texts
        captured = []
        async def observe_result(*args, **kwargs):
            result = await embed(*args, **kwargs)
            captured.append(result)
            return result
        handler._service._embedding.embed_texts = observe_result
        record = handler._jobs.record_provider_outcome
        async def alter_transient_after_save(operation):
            await record(operation)
            captured[0].vectors[0][0] = 9.0
        handler._jobs.record_provider_outcome = alter_transient_after_save
        await handler(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        written = handler._service._store.upsert.await_args.args[0]
        assert written.embedding == job.provider_operation.response.vectors[0] == [1.0, 0.0]


@pytest.mark.asyncio
async def test_invocation_does_not_renew_a_claim_that_expired_during_preparation(embedding_job, monkeypatch):
    h = embedding_job
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="worker-1")
    await h.jobs.prepare_completion_intent(claim, replica_required=False)
    with embedding_endpoint("openai", outcome=200) as endpoint:
        request = CaseEmbeddingRequest.build("fixture text", environment="qa", mode_key="api_testing", config=endpoint.config)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '2 seconds' WHERE task_id=%s", (claim.task_id,))
        original_hash = job_module.approval_value_hash
        def delay_after_preflight(value):
            time.sleep(2.1)
            return original_hash(value)
        monkeypatch.setattr(job_module, "approval_value_hash", delay_after_preflight)
        before = row(h)
        with pytest.raises(RuntimeError, match="claim"):
            await h.jobs.prepare_provider_operation(claim, request)
        assert row(h) == before and not endpoint.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["empty", "nonfinite", "dimension", "model", "unavailable", "cancelled"])
async def test_invalid_or_unavailable_runtime_outcome_never_reaches_vector_writer(embedding_job, change):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        handler = fresh_handler(h, endpoint)
        runtime = handler._service._embedding
        result = EmbeddingBatchResult(vectors=[[1.0, 0.0]], model_name=endpoint.config.name,
            provider=endpoint.config.provider, adapter="fixture-original", original_dimension=2,
            stored_dimension=2, latency_ms=1, normalized=True, embedding_version="fixture-v1",
            model_key=endpoint.config.key, model_id=endpoint.config.model_id)
        if change == "empty":
            result = replace(result, vectors=[])
        elif change == "nonfinite":
            result = replace(result, vectors=[[float("nan"), 0.0]])
        elif change == "dimension":
            result = replace(result, stored_dimension=3)
        elif change == "model":
            result = replace(result, model_id="other-model")
        if change in {"unavailable", "cancelled"}:
            exception = EmbeddingConfigurationUnavailable("embedding_retrieval") if change == "unavailable" else asyncio.CancelledError()
            runtime.embed_texts = AsyncMock(side_effect=exception)
        else:
            runtime.embed_texts = AsyncMock(return_value=result)
        with pytest.raises((ValueError, EmbeddingConfigurationUnavailable, asyncio.CancelledError)):
            await handler(QueuedTask("1-0", h.payload))
        handler._service._store.upsert.assert_not_awaited()
        job = await h.jobs.get(h.payload["task_id"])
        operation = job.provider_operation
        assert operation.status == ("unavailable" if change == "unavailable" else "unknown")
        assert operation.response is None and operation.completed_at is not None
        assert not endpoint.requests and job.status == "recovery_required"


@pytest.mark.asyncio
async def test_preparation_is_single_use_and_old_claim_does_not_gain_invocation(embedding_job):
    h = embedding_job
    old = await h.jobs.begin(h.payload["task_id"], worker_id="same-worker")
    expire(h)
    current = await h.jobs.begin(old.task_id, worker_id="same-worker")
    await h.jobs.prepare_completion_intent(current, replica_required=False)
    with embedding_endpoint("openai", outcome=200) as endpoint:
        request = CaseEmbeddingRequest.build("fixture text", environment="qa", mode_key="api_testing", config=endpoint.config)
        before = row(h)
        with pytest.raises(RuntimeError, match="claim"):
            await h.jobs.prepare_provider_operation(old, request)
        assert row(h) == before
        results = await asyncio.gather(*(h.jobs.prepare_provider_operation(current, request) for _ in range(2)), return_exceptions=True)
        assert sum(isinstance(value, CaseEmbeddingOperation) for value in results) == 1
        assert sum(isinstance(value, RuntimeError) for value in results) == 1
        operation = (await h.jobs.get(old.task_id)).provider_operation
        assert operation.execution_attempt == current.attempts == 2 and operation.status == "invoking"
        before = row(h)
        with pytest.raises(RuntimeError):
            await h.jobs.prepare_provider_operation(current, request)
        assert row(h) == before and not endpoint.requests


@pytest.mark.asyncio
async def test_provider_logs_and_repr_do_not_expose_request_credential_or_vector(embedding_job, caplog):
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        endpoint.config.extra_headers = {"X-Fixture-Credential": "private-extra-header-value"}
        handler = fresh_handler(h, endpoint)
        handler._service._store.upsert.side_effect = ConnectionError("private-vector-writer-body")
        with caplog.at_level("INFO"), pytest.raises(ConnectionError):
            await handler(QueuedTask("1-0", h.payload))
        operation = (await h.jobs.get(h.payload["task_id"])).provider_operation
        assert "private-extra-header-value" not in operation.model_dump_json()
        rendered = []
        for record in caplog.records:
            ContextFilter().filter(record)
            rendered.append(ContextFormatter(LOG_FORMAT).format(record))
        text = "\n".join(rendered) + repr(operation)
        assert operation.operation_id in text and " completed]" in text
        for private in ("private-extra-header-value", "fixture-local-http-only", "must-not-leak", "Valid login",
            "private-vector-writer-body", "[1.0, 0.0]", operation.invocation_id):
            assert private not in text


@pytest.mark.asyncio
async def test_distinct_jobs_preserve_existing_embedding_cache_reuse(embedding_job):
    h = embedding_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        first = fresh_handler(h, endpoint)
        cache = first._service._embedding._redis_cache
        await first(QueuedTask("1-0", h.payload))
        second_payload = {**h.payload, "task_id": h.payload["task_id"] + "_separate-job"}
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            assert h.jobs.insert_job(cur, second_payload, table_name=h.jobs._table)
        second = fresh_handler(h, endpoint)
        second._service._embedding._redis_cache = cache
        await second(QueuedTask("2-0", second_payload))
        assert len(endpoint.requests) == 1, "receipt integration disabled the existing shared embedding cache"
        original = await h.jobs.get(h.payload["task_id"])
        cached = await h.jobs.get(second_payload["task_id"])
        assert original.provider_operation.operation_id != cached.provider_operation.operation_id
        assert original.provider_operation.response.vectors == cached.provider_operation.response.vectors
        assert original.status == cached.status == "completed"
