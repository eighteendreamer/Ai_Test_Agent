"""Read page source and embedding evidence without invoking or repairing it."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.schemas.page_memory_projection import page_memory_id
from src.schemas.memory import MemoryWriteRequest
from tests.test_memory_embedding_backfill_receipts import memory_backfill, Provider, maintenance_environment
from tests.test_page_memory_projection import page_memory, page_arguments
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, start
from src.runtime.execution_context import framework_owner_scope
from src.runtime.store import ContinuationLeaseLostError


def original_rows(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        result = {}
        for table in (h.settings.database.postgres_memory_table, h.store._page_projections.table, h.store._embedding_operations.table):
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is None:
                result[table] = None
            else:
                cur.execute(f"SELECT to_jsonb(original) AS record FROM {table} original ORDER BY 1")
                result[table] = cur.fetchall()
        return result


@pytest.mark.asyncio
async def test_page_diagnosis_without_source_does_not_initialize_or_grant_replay(page_memory):
    h = page_memory
    identity = page_memory_id("page-session", "page-turn", "page-call", 0)
    before = original_rows(h)
    report = await h.store.reconcile_page_memory(identity)
    assert report.status == "not_recorded" and report.reason_code == "source_store_missing"
    assert report.source_recorded is False and report.memory_row_present is False
    assert report.automatic_replay_allowed is False
    assert report.snapshot_id and report.observed_at.tzinfo is not None
    assert original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_cli_reads_unknown_in_an_independent_process(page_memory):
    h, provider = page_memory, Provider(unknown=True)
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    before = original_rows(h)
    process = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-m", "src.cli.reconcile_page_memory", "--memory-id", result.memory_id],
        env=maintenance_environment(h), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 0, (process.stdout, process.stderr)
    report = json.loads(process.stdout)
    assert report["status"] == "unknown" and report["embedding_operation_id"] == result.embedding_operation_id
    assert report["automatic_replay_allowed"] is False
    assert "private-" not in process.stdout + process.stderr
    assert len(provider.calls) == 1 and original_rows(h) == before


async def prepare_source_only(h, monkeypatch):
    points = []

    async def stop_before_invocation(batch):
        points.extend(batch)
        raise ConnectionError("controlled source-only boundary")

    with monkeypatch.context() as boundary:
        boundary.setattr(h.store, "prepare_embedding_backfill", stop_before_invocation)
        with pytest.raises(ConnectionError):
            await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).write_page_memory(**page_arguments())
    return points[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["source_only", "invoking", "unknown", "unavailable", "response_saved", "completed",
    "metadata_drift", "missing_row", "missing_embedding_proof"])
async def test_page_diagnosis_verifies_source_and_embedding_without_mutation(page_memory, monkeypatch, phase):
    from src.application.context.embedding_runtime_service import EmbeddingConfigurationUnavailable

    h = page_memory
    identity = page_memory_id("page-session", "page-turn", "page-call", 0)
    provider = Provider(unknown=phase == "unknown")
    if phase in {"source_only", "invoking"}:
        point = await prepare_source_only(h, monkeypatch)
        if phase == "invoking":
            await h.store.prepare_embedding_backfill([point])
    elif phase == "unavailable":
        class Missing(Provider):
            async def embed_texts(self, _texts):
                raise EmbeddingConfigurationUnavailable("embedding_retrieval")
        await MemoryRuntimeService(h.store, embedding_runtime_service=Missing()).write_page_memory(**page_arguments())
    elif phase == "response_saved":
        def reject_application(*_args, **_kwargs):
            raise ConnectionError("known response; SQL not applied")
        with monkeypatch.context() as fault:
            fault.setattr(h.store, "_update_embeddings_sync", reject_application)
            with pytest.raises(ConnectionError):
                await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    else:
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    if phase in {"metadata_drift", "missing_row", "missing_embedding_proof"}:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if phase == "metadata_drift":
                cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
                    "jsonb_set(metadata,'{title}','\"changed\"'::jsonb) WHERE id=%s", (identity,))
            elif phase == "missing_row":
                cur.execute(f"DELETE FROM {h.settings.database.postgres_memory_table} WHERE id=%s", (identity,))
            else:
                cur.execute(f"DELETE FROM {h.store._embedding_operations.table} WHERE memory_id=%s", (identity,))
    before = original_rows(h)
    calls = len(provider.calls)
    report = await PostgresVectorMemoryStore(h.settings).reconcile_page_memory(identity)
    expected = {"source_only": "source_verified", "invoking": "unknown", "metadata_drift": "drifted",
        "missing_row": "drifted", "missing_embedding_proof": "drifted"}.get(phase, phase)
    assert report.status == expected and report.source_recorded is True
    assert report.memory_row_present is (phase != "missing_row")
    assert report.embedding_status == ("invoking" if phase == "invoking" else None if phase in {"source_only", "missing_embedding_proof"}
        else "completed" if phase in {"response_saved", "completed", "metadata_drift", "missing_row"} else phase)
    assert report.automatic_replay_allowed is False
    encoded = report.model_dump_json()
    assert "private-" not in encoded and '"vector"' not in encoded and '"request"' not in encoded and '"invocation_id"' not in encoded
    assert len(provider.calls) == calls and original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_missing_tables_and_unreceipted_rows_are_not_execution_facts(page_memory):
    h = page_memory
    settings = h.settings.model_copy(deep=True)
    settings.database.postgres_memory_table += "_absent"
    report = await PostgresVectorMemoryStore(settings).reconcile_page_memory("not-recorded")
    assert report.status == "not_recorded" and report.source_store_present is False and report.memory_store_present is False
    assert report.automatic_replay_allowed is False
    await h.store.write(MemoryWriteRequest(content="private-unreceipted-page", metadata={"memory_id": "unreceipted"}))
    before = original_rows(h)
    report = await h.store.reconcile_page_memory("unreceipted")
    assert report.status == "not_recorded" and report.memory_row_present is True
    assert report.embedding_operation_id is None and report.source_recorded is False
    assert original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_existing_store_without_target_receipt_stays_not_recorded(page_memory):
    h = page_memory
    await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).write_page_memory(**page_arguments())
    before = original_rows(h)
    report = await h.store.reconcile_page_memory("different-page")
    assert report.status == "not_recorded" and report.reason_code == "source_not_recorded"
    assert report.source_store_present is True and report.source_recorded is False
    assert report.memory_row_present is False and original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_missing_memory_store_does_not_recreate_it(page_memory):
    h = page_memory
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).write_page_memory(**page_arguments())
    # This is the UUID-named table owned by this fixture, never an application table.
    assert h.settings.database.postgres_memory_table.startswith("backfill_receipt_")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")
    before = original_rows(h)
    report = await h.store.reconcile_page_memory(result.memory_id)
    assert report.status == "drifted" and report.reason_code == "memory_store_missing"
    assert report.source_recorded is True and report.memory_store_present is False
    assert report.memory_row_present is False and original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_does_not_promote_a_foreign_embedding_proof(page_memory):
    h, provider = page_memory, Provider()
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    operation = await h.store.get_embedding_backfill_operation(result.embedding_operation_id)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
            "jsonb_set(metadata,'{title}','\"changed\"'::jsonb) WHERE id=%s", (result.memory_id,))
        cur.execute(f"SELECT *,embedding::text AS embedding FROM {h.settings.database.postgres_memory_table} WHERE id=%s", (result.memory_id,))
        forged = operation.model_copy(update={"applied_row_sha256": h.store._embedding_operations.row_hash(cur.fetchone())})
        cur.execute(f"UPDATE {h.store._embedding_operations.table} SET record=%s::jsonb WHERE operation_id=%s",
            (forged.model_dump_json(), operation.operation_id))
    before = original_rows(h)
    report = await h.store.reconcile_page_memory(result.memory_id)
    assert report.status == "drifted" and report.reason_code == "source_proof_mismatch"
    assert report.embedding_status == "completed" and report.response_recorded is True
    assert original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_uses_one_read_only_snapshot_during_concurrent_drift(page_memory, monkeypatch):
    h = page_memory
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).write_page_memory(**page_arguments())
    find = h.store._page_projections.find

    def source_then_drift(cur, identity):
        original = find(cur, identity)
        cur.execute("SHOW transaction_read_only")
        assert cur.fetchone()["transaction_read_only"] == "on"
        cur.execute("SHOW transaction_isolation")
        assert cur.fetchone()["transaction_isolation"] == "repeatable read"
        with postgres_connect(h.settings) as conn, conn.cursor() as writer:
            writer.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET summary='concurrent change' WHERE id=%s", (identity,))
        return original

    with monkeypatch.context() as concurrent:
        concurrent.setattr(h.store._page_projections, "find", source_then_drift)
        observed = await h.store.reconcile_page_memory(result.memory_id)
    assert observed.status == "completed"
    before = original_rows(h)
    assert (await h.store.reconcile_page_memory(result.memory_id)).status == "drifted"
    assert original_rows(h) == before


@pytest.mark.asyncio
async def test_invalid_page_original_is_rejected_without_private_cli_traceback(page_memory):
    h = page_memory
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=Provider()).write_page_memory(**page_arguments())
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._page_projections.table} SET record="
            "jsonb_set(record,'{intent,request,content}','\"private-invalid-original\"'::jsonb) WHERE memory_id=%s", (result.memory_id,))
    before = original_rows(h)
    with pytest.raises(ValueError, match="digest differs"):
        await h.store.reconcile_page_memory(result.memory_id)
    process = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-m", "src.cli.reconcile_page_memory", "--memory-id", result.memory_id],
        env=maintenance_environment(h), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 1 and "page_memory_reconciliation_failed" in process.stderr
    assert not process.stdout and "private-" not in process.stderr and "Traceback" not in process.stderr
    assert original_rows(h) == before


@pytest.mark.asyncio
async def test_page_diagnosis_after_owner_expiry_does_not_grant_execution(checkpoint_harness):
    h = checkpoint_harness
    h.settings.database.postgres_memory_table = h.prefix + "_page_diagnostic"
    store = PostgresVectorMemoryStore(h.settings)
    await store.initialize()
    await start(h)
    values = {**page_arguments(), "session_id": h.session_id, "turn_id": h.binding.turn_id}
    provider = Provider()
    service = MemoryRuntimeService(store, embedding_runtime_service=provider)
    try:
        with framework_owner_scope(h.owner.runtime_owner):
            result = await service.write_page_memory(**values)
        assert await h.store.renew_turn_execution(h.session_id, h.owner.lease_token, 0)
        owned = SimpleNamespace(settings=h.settings, store=store)
        before = original_rows(owned)
        with framework_owner_scope(h.owner.runtime_owner):
            report = await store.reconcile_page_memory(result.memory_id)
            assert report.status == "completed" and report.automatic_replay_allowed is False
            with pytest.raises(ContinuationLeaseLostError):
                await service.write_page_memory(**values)
        assert original_rows(owned) == before and len(provider.calls) == 1
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (store._page_projections.table, store._embedding_operations.table, h.settings.database.postgres_memory_table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")
