"""Backfill provider effects survive service reconstruction, without blind replay."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import multiprocessing
import os
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from src.application.context.embedding_runtime_service import EmbeddingBatchResult
from src.application.context.embedding_runtime_service import EmbeddingConfigurationUnavailable
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.core.config import get_settings
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.postgres_memory_embedding_operations import MemoryBackfillSourceChanged
from src.core.config import Settings
from src.schemas.memory import MemoryWriteRequest
from src.schemas.memory_embedding_backfill import MemoryEmbeddingBackfillOperation, backfill_operation_id
from tests.live_postgres_config import LivePostgresTestConfig


@pytest_asyncio.fixture
async def memory_backfill():
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_memory_table = "backfill_receipt_" + uuid4().hex[:12]
    store = PostgresVectorMemoryStore(settings)
    try:
        await store.initialize()
        yield SimpleNamespace(settings=settings, store=store)
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(settings.database.postgres_memory_table, 'emb_ops')}")
            cur.execute(f"DROP TABLE IF EXISTS {settings.database.postgres_memory_table}")


class Provider:
    def __init__(self, *, unknown=False):
        self.calls = []
        self.unknown = unknown

    async def embed_texts(self, texts):
        self.calls.append(list(texts))
        if self.unknown:
            raise ConnectionError("private-provider-outcome-unobserved")
        return EmbeddingBatchResult(
            vectors=[[1.0, 0.0] for _ in texts], model_name="fixture-embedding",
            provider="fixture", adapter="fixture", original_dimension=2,
            stored_dimension=2, latency_ms=1, normalized=False, embedding_version="fixture-v1",
        )


@pytest.mark.asyncio
async def test_unknown_backfill_is_not_resent_after_service_reconstruction(memory_backfill, caplog):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="private-backfill-content", summary="fixture"))
    provider = Provider(unknown=True)
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    with pytest.raises(ConnectionError):
        await service.backfill_missing_embeddings(limit=10, execute=True)
    assert len(provider.calls) == 1

    provider.unknown = False
    restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider)
    result = await restarted.backfill_missing_embeddings(limit=10, execute=True)

    assert len(provider.calls) == 1, "a fresh backfill execution resent an unknown provider request"
    assert result["updated"] == 0 and result["withheld_operation_total"] == 1
    assert await h.store.get_vector_record(point.id) is None
    assert "private-provider-outcome-unobserved" not in caplog.text
    assert "private-backfill-content" not in caplog.text


@pytest.mark.asyncio
async def test_completed_response_survives_row_transaction_failure(memory_backfill, monkeypatch):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="saved provider response"))
    provider = Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)

    def fail_update(*_args, **_kwargs):
        raise ConnectionError("injected failure after durable provider response")

    with monkeypatch.context() as fault:
        fault.setattr(h.store, "_update_embeddings_sync", fail_update)
        with pytest.raises(ConnectionError):
            await service.backfill_missing_embeddings(execute=True)
    operation_id = backfill_operation_id(point.id, point.updated_at)
    receipt = await h.store.get_embedding_backfill_operation(operation_id)
    assert receipt.status == "completed" and receipt.response.vector == [1.0, 0.0]
    assert receipt.applied_at is None and await h.store.get_vector_record(point.id) is None

    restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider)
    result = await restarted.backfill_missing_embeddings(execute=True)
    assert len(provider.calls) == 1 and result["updated"] == 1
    applied = await h.store.get_embedding_backfill_operation(operation_id)
    assert applied.response == receipt.response and applied.applied_at is not None
    assert applied.applied_row_sha256
    assert (await h.store.get_vector_record(point.id)).embedding == [1.0, 0.0]


@pytest.mark.asyncio
async def test_concurrent_first_backfill_only_invokes_once(memory_backfill, monkeypatch):
    h = memory_backfill
    await h.store.write(MemoryWriteRequest(content="concurrent backfill"))
    provider = Provider()
    listed, both_listed = [], asyncio.Event()
    list_missing = h.store.list_missing_embeddings

    async def list_together(limit):
        points = await list_missing(limit)
        listed.append(points)
        if len(listed) == 2:
            both_listed.set()
        await asyncio.wait_for(both_listed.wait(), 10)
        return points

    barrier = Barrier(2)
    initialize = h.store._embedding_operations.initialize

    def initialize_together(cur):
        assert not h.store._embedding_operations.exists(cur)
        barrier.wait(timeout=10)
        initialize(cur)

    monkeypatch.setattr(h.store, "list_missing_embeddings", list_together)
    monkeypatch.setattr(h.store._embedding_operations, "initialize", initialize_together)
    services = [MemoryRuntimeService(h.store, embedding_runtime_service=provider) for _ in range(2)]
    results = await asyncio.gather(*(service.backfill_missing_embeddings(execute=True) for service in services),
        return_exceptions=True)
    assert all(isinstance(result, dict) for result in results), [type(result).__name__ for result in results]
    assert len(provider.calls) == 1
    assert sum(result["updated"] for result in results) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision", "content_without_revision"])
async def test_source_drift_cannot_apply_a_saved_response(memory_backfill, monkeypatch, change):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="original source"))
    provider = Provider()
    original_embed = provider.embed_texts

    async def change_after_response(texts):
        response = await original_embed(texts)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            assignment = "updated_at=updated_at+interval '1 second'" if change == "revision" else "content='changed source'"
            cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET {assignment} WHERE id=%s", (point.id,))
        return response

    monkeypatch.setattr(provider, "embed_texts", change_after_response)
    with pytest.raises(MemoryBackfillSourceChanged, match="source changed"):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    operation = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
    assert operation.status == "completed" and operation.applied_at is None
    assert await h.store.get_vector_record(point.id) is None and len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["short", "nonfinite", "unavailable", "cancelled"])
async def test_invalid_or_unavailable_provider_outcome_is_durable(memory_backfill, outcome):
    h = memory_backfill
    points = [await h.store.write(MemoryWriteRequest(content=f"batch source {index}")) for index in range(2)]

    class InvalidProvider(Provider):
        async def embed_texts(self, texts):
            response = await super().embed_texts(texts)
            if outcome == "unavailable":
                raise EmbeddingConfigurationUnavailable("embedding_retrieval")
            if outcome == "cancelled":
                raise asyncio.CancelledError()
            return replace(response, vectors=[] if outcome == "short" else [[float("nan"), 0.0] for _ in texts])

    provider = InvalidProvider()
    expected = EmbeddingConfigurationUnavailable if outcome == "unavailable" else asyncio.CancelledError if outcome == "cancelled" else ValueError
    with pytest.raises(expected):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    for point in points:
        operation = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
        assert operation.status == ("unavailable" if outcome == "unavailable" else "unknown")
        assert operation.response is None and operation.applied_at is None
        assert await h.store.get_vector_record(point.id) is None
    preview = await MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider).backfill_missing_embeddings()
    assert preview["backfillable_total"] == 0 and preview["withheld_operation_total"] == 2
    assert len(provider.calls) == 1


def backfill_process(settings_data, window, entered, counter):
    async def run():
        settings = Settings.model_validate(settings_data)
        store = PostgresVectorMemoryStore(settings)

        async def pause():
            entered.set()
            await asyncio.Event().wait()

        class ProcessProvider(Provider):
            async def embed_texts(self, texts):
                with counter.get_lock():
                    counter.value += 1
                if window == "invoking":
                    await pause()
                return await super().embed_texts(texts)

        apply = store.apply_embedding_backfill

        async def apply_and_pause(operations):
            if window == "response":
                await pause()
            result = await apply(operations)
            if window == "applied":
                await pause()
            return result

        store.apply_embedding_backfill = apply_and_pause
        await MemoryRuntimeService(store, embedding_runtime_service=ProcessProvider()).backfill_missing_embeddings(execute=True)

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["invoking", "response", "applied"])
async def test_fresh_process_after_strong_kill_never_resends_provider_request(memory_backfill, window):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="strong kill source"))
    ctx = multiprocessing.get_context("spawn")
    entered, counter = ctx.Event(), ctx.Value("i", 0)
    process = ctx.Process(target=backfill_process, args=(h.settings.model_dump(mode="json"), window, entered, counter))
    process.start()
    try:
        assert await asyncio.to_thread(entered.wait, 35), "independent backfill did not reach the requested durable boundary"
        process.kill()
        await asyncio.to_thread(process.join, 10)
        assert process.exitcode is not None and process.exitcode != 0

        class NoReplayProvider(Provider):
            async def embed_texts(self, _texts):
                raise AssertionError("replacement process boundary must reuse receipts, never resend provider I/O")

        original = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
        restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=NoReplayProvider())
        result = await restarted.backfill_missing_embeddings(execute=True)
        assert counter.value == 1
        assert result["updated"] == (1 if window == "response" else 0)
        saved = await h.store.get_embedding_backfill_operation(original.operation_id)
        if window == "invoking":
            assert saved == original and saved.status == "invoking"
            assert result["withheld_operation_total"] == 1
        else:
            assert saved.status == "completed" and saved.response == original.response
            assert saved.applied_at is not None
            assert (await h.store.get_vector_record(point.id)).embedding == [1.0, 0.0]
            if window == "applied":
                assert saved == original
    finally:
        if process.is_alive():
            process.kill()
        await asyncio.to_thread(process.join, 10)
        process.close()


@pytest.mark.asyncio
async def test_real_row_and_application_receipt_transaction_rolls_back_together(memory_backfill, monkeypatch):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="atomic application source"))
    provider = Provider()
    record_applied = h.store._embedding_operations.record_applied

    def abort_after_row_and_receipt(cur, operations):
        record_applied(cur, operations)
        cur.execute(f"SELECT embedding FROM {h.settings.database.postgres_memory_table} WHERE id=%s", (point.id,))
        assert cur.fetchone()["embedding"] is not None
        raise ConnectionError("injected transaction rollback after row and application receipt")

    with monkeypatch.context() as fault:
        fault.setattr(h.store._embedding_operations, "record_applied", abort_after_row_and_receipt)
        with pytest.raises(ConnectionError):
            await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    operation_id = backfill_operation_id(point.id, point.updated_at)
    receipt = await h.store.get_embedding_backfill_operation(operation_id)
    assert receipt.status == "completed" and receipt.applied_at is None
    assert await h.store.get_vector_record(point.id) is None
    result = await MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    assert result["updated"] == 1 and len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["provider_response", "row_application"])
async def test_committed_sql_ack_loss_reuses_original_receipts(memory_backfill, monkeypatch, boundary):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="ACK unknown source"))
    provider = Provider()
    method = "record_embedding_backfill_outcomes" if boundary == "provider_response" else "apply_embedding_backfill"
    original = getattr(h.store, method)

    async def commit_then_lose_ack(operations):
        await original(operations)
        raise ConnectionError("injected ACK loss after SQL commit")

    with monkeypatch.context() as fault:
        fault.setattr(h.store, method, commit_then_lose_ack)
        with pytest.raises(ConnectionError):
            await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
    assert receipt.status == "completed"
    assert (receipt.applied_at is not None) == (boundary == "row_application")
    result = await MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    assert result["updated"] == (1 if boundary == "provider_response" else 0)
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_terminal_outcome_and_physical_row_drift_are_not_overwritten(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="terminal response source"))
    await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).backfill_missing_embeddings(execute=True)
    receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
    assert await h.store.apply_embedding_backfill([receipt]) == 0
    assert await h.store.get_embedding_backfill_operation(receipt.operation_id) == receipt
    changed_response = receipt.response.model_copy(update={"vector": [0.0, 1.0]})
    with pytest.raises(RuntimeError, match="differs from its invoking original"):
        await h.store.record_embedding_backfill_outcomes([receipt.model_copy(update={"response": changed_response})])
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET summary='physical row drift' WHERE id=%s", (point.id,))
    with pytest.raises(MemoryBackfillSourceChanged, match="Applied backfill row changed"):
        await h.store.apply_embedding_backfill([receipt])
    assert await h.store.get_embedding_backfill_operation(receipt.operation_id) == receipt


@pytest.mark.asyncio
async def test_ledger_index_and_record_identity_must_match(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="indexed receipt source"))
    await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).backfill_missing_embeddings(execute=True)
    operation_id = backfill_operation_id(point.id, point.updated_at)
    receipt = await h.store.get_embedding_backfill_operation(operation_id)
    with pytest.raises(ValueError, match="integer"):
        MemoryEmbeddingBackfillOperation.model_validate({**receipt.model_dump(), "schema_version": True})
    forged = receipt.model_copy(update={"memory_id": "foreign-memory",
        "operation_id": backfill_operation_id("foreign-memory", receipt.source_updated_at)})
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._embedding_operations.table} SET record=%s::jsonb WHERE operation_id=%s",
            (forged.model_dump_json(), operation_id))
    with pytest.raises(ValueError, match="index differs"):
        await h.store.get_embedding_backfill_operation(operation_id)


@pytest.mark.asyncio
async def test_real_waiter_cancellation_keeps_unknown_without_replay(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="cancelled request source"))
    entered = asyncio.Event()

    class WaitingProvider(Provider):
        async def embed_texts(self, texts):
            self.calls.append(list(texts))
            entered.set()
            await asyncio.Event().wait()

    provider = WaitingProvider()
    pending = asyncio.create_task(MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True))
    try:
        await asyncio.wait_for(entered.wait(), 10)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
        assert receipt.status == "unknown" and receipt.error_type == "CancelledError"
        result = await MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
        assert len(provider.calls) == 1 and result["withheld_operation_total"] == 1
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", [False, True])
async def test_outcome_formatter_preserves_operation_identity_without_private_material(memory_backfill, caplog, unavailable):
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="private-log-source"))

    class MissingConfiguration(Provider):
        async def embed_texts(self, _texts):
            raise EmbeddingConfigurationUnavailable("embedding_retrieval")

    provider = MissingConfiguration() if unavailable else Provider(unknown=True)
    error = EmbeddingConfigurationUnavailable if unavailable else ConnectionError
    with pytest.raises(error):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    name = "memory_embedding_backfill_configuration_unavailable" if unavailable else "memory_embedding_backfill_failed"
    record = next(record for record in caplog.records if record.getMessage() == name)
    expected_id = backfill_operation_id(point.id, point.updated_at)
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert expected_id in rendered
    assert record.status == ("unavailable" if unavailable else "unknown")
    assert "private-log-source" not in rendered and "private-provider-outcome-unobserved" not in rendered


def physical_backfill_rows(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        rows = {}
        for table in (h.settings.database.postgres_memory_table, h.store._embedding_operations.table):
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is None:
                rows[table] = None
                continue
            cur.execute(f"SELECT to_jsonb(original) AS record FROM {table} original ORDER BY 1")
            rows[table] = cur.fetchall()
        return rows


@pytest.mark.asyncio
async def test_backfill_reconciliation_without_ledger_does_not_initialize_or_grant_replay(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="private-not-recorded-source"))
    operation_id = backfill_operation_id(point.id, point.updated_at)
    before = physical_backfill_rows(h)
    report = await h.store.reconcile_embedding_backfill(operation_id)
    assert report.status == "not_recorded" and report.reason_code == "operation_not_recorded"
    assert report.operation_id == operation_id and report.memory_id is None
    assert report.automatic_replay_allowed is False
    assert report.snapshot_id and report.observed_at.tzinfo is not None
    assert physical_backfill_rows(h) == before
    assert before[h.store._embedding_operations.table] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["invoking", "unknown", "unavailable", "response_saved", "applied", "drifted", "source_missing",
    "source_changed", "source_embedded_without_application_receipt"])
async def test_backfill_reconciliation_reads_original_receipt_without_writes(memory_backfill, phase):
    from src.schemas.memory_embedding_backfill import MemoryEmbeddingResponse

    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="private-reconciliation-source"))
    work, = await h.store.prepare_embedding_backfill([point])
    operation = work.operation
    if phase != "invoking":
        update = {"status": phase if phase in {"unknown", "unavailable"} else "completed",
            "completed_at": datetime.now(timezone.utc)}
        if update["status"] == "completed":
            result = await Provider().embed_texts(["private-reconciliation-source"])
            update["response"] = MemoryEmbeddingResponse.from_result(result, 0)
        else:
            update["error_type"] = "ConnectionError" if phase == "unknown" else "EmbeddingConfigurationUnavailable"
        operation = operation.model_copy(update=update)
        await h.store.record_embedding_backfill_outcomes([operation])
    if phase in {"applied", "drifted"}:
        await h.store.apply_embedding_backfill([operation])
    if phase in {"drifted", "source_missing", "source_changed", "source_embedded_without_application_receipt"}:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if phase == "source_missing":
                command = "DELETE FROM {table} WHERE id=%s"
            elif phase == "source_embedded_without_application_receipt":
                command = "UPDATE {table} SET embedding='[0,1]'::vector WHERE id=%s"
            else:
                command = "UPDATE {table} SET content='physical drift' WHERE id=%s"
            cur.execute(command.format(table=h.settings.database.postgres_memory_table), (point.id,))
    before = physical_backfill_rows(h)
    report = await PostgresVectorMemoryStore(h.settings).reconcile_embedding_backfill(operation.operation_id)
    expected = "unknown" if phase == "invoking" else "drifted" if phase.startswith("source_") else phase
    assert report.status == expected and report.memory_id == point.id
    if phase.startswith("source_"):
        assert report.reason_code == phase
    assert report.operation_status == operation.status and report.automatic_replay_allowed is False
    assert report.response_recorded is (operation.response is not None)
    assert report.snapshot_id and report.observed_at.tzinfo is not None
    encoded = report.model_dump_json()
    assert "private-reconciliation-source" not in encoded and operation.invocation_id not in encoded
    assert '"vector"' not in encoded and '"response"' not in encoded
    assert physical_backfill_rows(h) == before


@pytest.mark.asyncio
async def test_backfill_reconciliation_cli_is_read_only_in_an_independent_process(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="private-cli-source"))
    provider = Provider(unknown=True)
    with pytest.raises(ConnectionError):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    operation_id = backfill_operation_id(point.id, point.updated_at)
    before = physical_backfill_rows(h)
    environment = {**os.environ, "DATABASE__POSTGRES_MEMORY_TABLE": h.settings.database.postgres_memory_table,
        "DATABASE__MYSQL_PORT": "1", "PYTHONIOENCODING": "utf-8"}
    for key in ("host", "port", "user", "password", "database"):
        environment["DATABASE__POSTGRES_" + key.upper()] = str(getattr(h.settings.database, "postgres_" + key))
    result = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-m", "src.cli.reconcile_memory_embeddings", "--operation-id", operation_id],
        env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    report = json.loads(result.stdout)
    assert report["status"] == "unknown" and report["operation_id"] == operation_id
    assert report["automatic_replay_allowed"] is False
    assert "private-cli-source" not in result.stdout + result.stderr
    assert len(provider.calls) == 1 and physical_backfill_rows(h) == before


@pytest.mark.asyncio
async def test_backfill_reconciliation_uses_one_read_only_snapshot_during_concurrent_change(memory_backfill, monkeypatch):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="snapshot source"))
    await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).backfill_missing_embeddings(execute=True)
    operation_id = backfill_operation_id(point.id, point.updated_at)
    original_read = h.store._embedding_operations.read

    def read_then_change(cur, selected_id, **kwargs):
        receipt = original_read(cur, selected_id, **kwargs)
        cur.execute("SHOW transaction_read_only")
        assert cur.fetchone()["transaction_read_only"] == "on"
        cur.execute("SHOW transaction_isolation")
        assert cur.fetchone()["transaction_isolation"] == "repeatable read"
        with postgres_connect(h.settings) as conn, conn.cursor() as writer:
            writer.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET summary='concurrent drift' WHERE id=%s", (point.id,))
        return receipt

    with monkeypatch.context() as concurrent:
        concurrent.setattr(h.store._embedding_operations, "read", read_then_change)
        snapshot = await h.store.reconcile_embedding_backfill(operation_id)
    assert snapshot.status == "applied"
    next_snapshot = await h.store.reconcile_embedding_backfill(operation_id)
    assert next_snapshot.status == "drifted" and next_snapshot.reason_code == "applied_row_drifted"
    assert next_snapshot.automatic_replay_allowed is False


@pytest.mark.asyncio
async def test_backfill_reconciliation_rejects_invalid_original_without_overwriting(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="invalid-original-source"))
    work, = await h.store.prepare_embedding_backfill([point])
    operation = work.operation
    forged = operation.model_copy(update={"memory_id": "foreign-memory",
        "operation_id": backfill_operation_id("foreign-memory", operation.source_updated_at)})
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._embedding_operations.table} SET record=%s::jsonb WHERE operation_id=%s",
            (forged.model_dump_json(), operation.operation_id))
    before = physical_backfill_rows(h)
    with pytest.raises(ValueError, match="index differs"):
        await h.store.reconcile_embedding_backfill(operation.operation_id)
    assert physical_backfill_rows(h) == before


def maintenance_environment(h):
    environment = {**os.environ, "DATABASE__POSTGRES_MEMORY_TABLE": h.settings.database.postgres_memory_table,
        "DATABASE__MYSQL_PORT": "1", "PYTHONIOENCODING": "utf-8"}
    for key in ("host", "port", "user", "password", "database"):
        environment["DATABASE__POSTGRES_" + key.upper()] = str(getattr(h.settings.database, "postgres_" + key))
    return environment


async def apply_receipt_cli(h, operation_id, *, execute=False):
    command = [sys.executable, "-m", "src.cli.apply_memory_embedding_receipt", "--operation-id", operation_id]
    if execute:
        command.append("--execute")
    return await asyncio.to_thread(subprocess.run, command, env=maintenance_environment(h),
        capture_output=True, text=True, encoding="utf-8", timeout=30)


async def save_response_before_application(h, monkeypatch):
    point = await h.store.write(MemoryWriteRequest(content="private-compensation-source"))
    provider = Provider()

    def fail_application(*_args, **_kwargs):
        raise ConnectionError("response saved; application not committed")

    with monkeypatch.context() as fault:
        fault.setattr(h.store, "_update_embeddings_sync", fail_application)
        with pytest.raises(ConnectionError):
            await MemoryRuntimeService(h.store, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
    assert receipt.status == "completed" and receipt.applied_at is None
    assert len(provider.calls) == 1 and await h.store.get_vector_record(point.id) is None
    return point, receipt, provider


@pytest.mark.asyncio
async def test_saved_response_compensation_cli_previews_then_applies_without_a_provider(memory_backfill, monkeypatch):
    h = memory_backfill
    point, receipt, provider = await save_response_before_application(h, monkeypatch)
    before = physical_backfill_rows(h)
    preview = await apply_receipt_cli(h, receipt.operation_id)
    assert preview.returncode == 0, (preview.stdout, preview.stderr)
    report = json.loads(preview.stdout)
    assert report["execute"] is False and report["updated"] == 0
    assert report["observation"]["status"] == "response_saved"
    assert physical_backfill_rows(h) == before
    applied = await apply_receipt_cli(h, receipt.operation_id, execute=True)
    assert applied.returncode == 0, (applied.stdout, applied.stderr)
    report = json.loads(applied.stdout)
    assert report["execute"] is True and report["updated"] == 1
    assert report["observation"]["status"] == "applied"
    assert (await h.store.get_vector_record(point.id)).embedding == receipt.response.vector
    after = physical_backfill_rows(h)
    repeated = await apply_receipt_cli(h, receipt.operation_id, execute=True)
    assert repeated.returncode == 0 and json.loads(repeated.stdout)["updated"] == 0
    assert physical_backfill_rows(h) == after and len(provider.calls) == 1
    for result in (preview, applied, repeated):
        assert "private-compensation-source" not in result.stdout + result.stderr
        assert '"vector"' not in result.stdout and receipt.invocation_id not in result.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["invoking", "unknown", "unavailable"])
async def test_noncompleted_receipt_is_rejected_by_authoritative_gate_before_response_access(memory_backfill, status):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="unknown-response-source"))
    work, = await h.store.prepare_embedding_backfill([point])
    receipt = work.operation
    if status != "invoking":
        receipt = receipt.model_copy(update={"status": status, "completed_at": datetime.now(timezone.utc)})
        await h.store.record_embedding_backfill_outcomes([receipt])
    before = physical_backfill_rows(h)
    with pytest.raises(RuntimeError, match="no matching response"):
        await h.store.apply_embedding_backfill([receipt])
    rejected = await apply_receipt_cli(h, receipt.operation_id, execute=True)
    assert rejected.returncode == 1 and "error_type=RuntimeError" in rejected.stderr
    assert not rejected.stdout and "unknown-response-source" not in rejected.stderr
    assert physical_backfill_rows(h) == before


@pytest.mark.asyncio
async def test_compensation_without_ledger_does_not_initialize_or_create_an_invocation(memory_backfill):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="unrecorded-source"))
    operation_id = backfill_operation_id(point.id, point.updated_at)
    before = physical_backfill_rows(h)
    preview = await apply_receipt_cli(h, operation_id)
    assert preview.returncode == 0 and json.loads(preview.stdout)["observation"]["status"] == "not_recorded"
    execute = await apply_receipt_cli(h, operation_id, execute=True)
    assert execute.returncode == 1 and "error_type=ValueError" in execute.stderr
    assert not execute.stdout and physical_backfill_rows(h) == before
    assert before[h.store._embedding_operations.table] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["revision", "content_without_revision", "deleted"])
async def test_saved_response_compensation_rejects_source_drift_without_changes(memory_backfill, monkeypatch, change):
    h = memory_backfill
    point, receipt, provider = await save_response_before_application(h, monkeypatch)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if change == "deleted":
            statement = "DELETE FROM {table} WHERE id=%s"
        elif change == "revision":
            statement = "UPDATE {table} SET updated_at=updated_at+interval '1 second' WHERE id=%s"
        else:
            statement = "UPDATE {table} SET content='changed source' WHERE id=%s"
        cur.execute(statement.format(table=h.settings.database.postgres_memory_table), (point.id,))
    before = physical_backfill_rows(h)
    rejected = await apply_receipt_cli(h, receipt.operation_id, execute=True)
    assert rejected.returncode == 1 and "error_type=MemoryBackfillSourceChanged" in rejected.stderr
    assert not rejected.stdout and "private-compensation-source" not in rejected.stderr
    assert physical_backfill_rows(h) == before and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_concurrent_compensation_cli_applies_one_saved_response_once(memory_backfill, monkeypatch):
    h = memory_backfill
    point, receipt, provider = await save_response_before_application(h, monkeypatch)
    results = await asyncio.gather(*(apply_receipt_cli(h, receipt.operation_id, execute=True) for _ in range(2)))
    assert all(result.returncode == 0 for result in results), [(result.stdout, result.stderr) for result in results]
    assert sorted(json.loads(result.stdout)["updated"] for result in results) == [0, 1]
    assert all(json.loads(result.stdout)["observation"]["status"] == "applied" for result in results)
    assert (await h.store.get_vector_record(point.id)).embedding == receipt.response.vector
    assert len(provider.calls) == 1


def apply_receipt_process(settings_data, operation_id, window, entered):
    from src.cli import apply_memory_embedding_receipt as command
    from src.infrastructure.postgres_memory_embedding_operations import PostgresMemoryEmbeddingOperations

    command.get_settings = lambda: Settings.model_validate(settings_data)
    blocked = multiprocessing.Event()
    if window == "before_commit":
        record = PostgresMemoryEmbeddingOperations.record_applied

        def hold_transaction(self, cur, operations):
            record(self, cur, operations)
            entered.set()
            assert blocked.wait(90), "compensation transaction gate was not killed"

        PostgresMemoryEmbeddingOperations.record_applied = hold_transaction
    else:
        update = PostgresVectorMemoryStore._update_embeddings_sync

        def lose_ack(self, *args, **kwargs):
            result = update(self, *args, **kwargs)
            entered.set()
            assert blocked.wait(90), "compensation commit gate was not killed"
            return result

        PostgresVectorMemoryStore._update_embeddings_sync = lose_ack
    asyncio.run(command._run(SimpleNamespace(operation_id=operation_id, execute=True)))


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["before_commit", "after_commit"])
async def test_compensation_strong_kill_reuses_original_response_and_atomic_row_receipt(memory_backfill, monkeypatch, window):
    h = memory_backfill
    point, receipt, provider = await save_response_before_application(h, monkeypatch)
    ctx = multiprocessing.get_context("spawn")
    entered = ctx.Event()
    child = ctx.Process(target=apply_receipt_process, args=(h.settings.model_dump(mode="json"), receipt.operation_id, window, entered))
    child.start()
    try:
        assert await asyncio.to_thread(entered.wait, 35), "compensation process did not reach its SQL boundary"
        child.kill()
        await asyncio.to_thread(child.join, 10)
        assert child.exitcode is not None and child.exitcode != 0
        observed = await h.store.get_embedding_backfill_operation(receipt.operation_id)
        assert observed.response == receipt.response
        if window == "before_commit":
            assert observed == receipt and await h.store.get_vector_record(point.id) is None
        else:
            assert observed.applied_at is not None and observed.applied_row_sha256
            assert (await h.store.get_vector_record(point.id)).embedding == receipt.response.vector
        before = physical_backfill_rows(h)
        restored = await apply_receipt_cli(h, receipt.operation_id, execute=True)
        assert restored.returncode == 0, (restored.stdout, restored.stderr)
        assert json.loads(restored.stdout)["updated"] == int(window == "before_commit")
        assert json.loads(restored.stdout)["observation"]["status"] == "applied"
        if window == "after_commit":
            assert physical_backfill_rows(h) == before
        assert len(provider.calls) == 1
    finally:
        if child.is_alive():
            child.kill()
        await asyncio.to_thread(child.join, 10)
        child.close()
