"""Page-derived Memory uses one frozen source and the existing embedding ledger."""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import json
import multiprocessing
from types import SimpleNamespace

import pytest
import pytest_asyncio

from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from tests.test_memory_embedding_backfill_receipts import memory_backfill, Provider
from tests.test_memory_embedding_backfill_receipts import physical_backfill_rows
from src.infrastructure.postgres_memory_embedding_operations import MemoryBackfillSourceChanged
from src.schemas.memory import MemoryWriteRequest
from src.schemas.page_memory_projection import page_memory_id
from src.application.testing.ui_exploration_service import UIExplorationService
from tests.test_framework_checkpoint_fencing import checkpoint_harness, start
from tests.test_agent_task_dispatch import harness
from src.runtime.execution_context import framework_owner_scope
from src.runtime.store import ContinuationLeaseLostError
from src.core.config import Settings


@pytest_asyncio.fixture
async def page_memory(memory_backfill):
    h = memory_backfill
    try:
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(h.settings.database.postgres_memory_table, 'page_ops')}")


def page_arguments():
    return dict(session_id="page-session", turn_id="page-turn", trace_id="page-trace",
        title="private-page-title", current_url="https://example.test/private-page",
        summary="private-page-summary", selectors=["private-selector"], source_call_id="page-call")


@pytest.mark.asyncio
async def test_same_page_unknown_embedding_is_not_repeated_after_service_reconstruction(page_memory):
    h = page_memory
    provider = Provider(unknown=True)
    first = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    initial = await first.write_page_memory(**page_arguments())
    restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider)
    repeated = await restarted.write_page_memory(**page_arguments())
    assert initial == repeated and initial.status == "unknown"
    assert len(provider.calls) == 1, "the same page request resent an unknown embedding effect"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS total FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["total"] == 1
    preview = await restarted.backfill_missing_embeddings(execute=True)
    assert preview["withheld_operation_total"] == 1 and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_completed_page_reuses_original_row_and_embedding_receipt(page_memory):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    first = await service.write_page_memory(**page_arguments())
    before = physical_backfill_rows(h)
    restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider)
    assert await restarted.write_page_memory(**page_arguments()) == first
    assert first.status == "completed" and len(provider.calls) == 1
    assert physical_backfill_rows(h) == before


@pytest.mark.asyncio
async def test_concurrent_page_source_only_invokes_one_embedding(page_memory):
    h, provider = page_memory, Provider()
    services = [MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider) for _ in range(2)]
    results = await asyncio.gather(*(service.write_page_memory(**page_arguments()) for service in services))
    assert len({result.memory_id for result in results}) == 1 and len(provider.calls) == 1
    assert (await services[0].write_page_memory(**page_arguments())).status == "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("summary", "changed"), ("title", "changed"), ("selectors", ["changed"])])
async def test_page_source_drift_never_replaces_original_or_resends(page_memory, field, value):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    await service.write_page_memory(**page_arguments())
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged, match="frozen original"):
        await service.write_page_memory(**{**page_arguments(), field: value})
    assert physical_backfill_rows(h) == before and len(provider.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["missing", "physical"])
async def test_page_source_missing_or_changed_row_is_not_recreated(page_memory, mutation):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    result = await service.write_page_memory(**page_arguments())
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        sql = "DELETE FROM {table} WHERE id=%s" if mutation == "missing" else "UPDATE {table} SET content='drift' WHERE id=%s"
        cur.execute(sql.format(table=h.settings.database.postgres_memory_table), (result.memory_id,))
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged, match="changed or disappeared"):
        await service.write_page_memory(**page_arguments())
    assert physical_backfill_rows(h) == before and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_saved_page_response_is_reused_after_application_failure(page_memory, monkeypatch):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)

    def fail(*_args, **_kwargs):
        raise ConnectionError("application transaction not committed")

    with monkeypatch.context() as fault:
        fault.setattr(h.store, "_update_embeddings_sync", fail)
        with pytest.raises(ConnectionError):
            await service.write_page_memory(**page_arguments())
    result = await service.write_page_memory(**page_arguments())
    assert result.status == "completed" and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_page_source_row_and_original_receipt_roll_back_together(page_memory, monkeypatch):
    h, provider = page_memory, Provider()
    record = h.store._page_projections.record

    def abort(cur, intent, row):
        record(cur, intent, row)
        cur.execute(f"SELECT count(*) AS total FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["total"] == 1
        raise ConnectionError("rollback after source receipt")

    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    with monkeypatch.context() as fault:
        fault.setattr(h.store._page_projections, "record", abort)
        with pytest.raises(ConnectionError):
            await service.write_page_memory(**page_arguments())
    assert provider.calls == []
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS total FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["total"] == 0
        cur.execute("SELECT to_regclass(%s) AS relation", (h.store._page_projections.table,))
        assert cur.fetchone()["relation"] is None
    assert (await service.write_page_memory(**page_arguments())).status == "completed"
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_page_source_commit_ack_loss_does_not_duplicate_original(page_memory, monkeypatch):
    h, provider = page_memory, Provider()
    write = h.store._write_sync

    def lose_ack(*args, **kwargs):
        write(*args, **kwargs)
        raise ConnectionError("source committed but ACK lost")

    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    with monkeypatch.context() as fault:
        fault.setattr(h.store, "_write_sync", lose_ack)
        with pytest.raises(ConnectionError):
            await service.write_page_memory(**page_arguments())
    assert not provider.calls
    assert (await service.write_page_memory(**page_arguments())).status == "completed"
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_unreceipted_page_row_is_never_adopted(page_memory):
    h, provider = page_memory, Provider()
    values = page_arguments()
    identity = page_memory_id(values["session_id"], values["turn_id"], values["source_call_id"], 0)
    await h.store.write(MemoryWriteRequest(content="unrelated row", metadata={"memory_id": identity}))
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged, match="no atomic source receipt"):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**values)
    assert physical_backfill_rows(h) == before and not provider.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["unavailable", "short", "nonfinite", "disabled"])
async def test_page_unavailable_and_invalid_outcomes_remain_visible_without_replay(page_memory, outcome):
    from src.application.context.embedding_runtime_service import EmbeddingConfigurationUnavailable

    h = page_memory

    class Invalid(Provider):
        async def embed_texts(self, texts):
            result = await super().embed_texts(texts)
            if outcome == "unavailable":
                raise EmbeddingConfigurationUnavailable("embedding_retrieval")
            return replace(result, vectors=[] if outcome == "short" else [[float("nan"), 0.]])

    provider = Invalid()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=None if outcome == "disabled" else provider)
    first = await service.write_page_memory(**page_arguments())
    assert first.status == ("unavailable" if outcome in {"unavailable", "disabled"} else "unknown")
    assert await service.write_page_memory(**page_arguments()) == first
    assert len(provider.calls) == int(outcome != "disabled")


@pytest.mark.asyncio
async def test_ui_page_projection_failure_is_visible_without_private_error_or_page(caplog):
    service = object.__new__(UIExplorationService)

    class Failing:
        async def write_page_memory(self, **_kwargs):
            raise ConnectionError("private-memory-error-and-token")

    service._memory_runtime_service = Failing()
    context = SimpleNamespace(session_id="s", turn_id="t", trace_id="trace", call_id="call", tool_job_id="", tool_key="ui-page-explorer")
    result = await service._write_page_memory({"pages": [{"title": "private-title", "url": "private-url"}]}, context)
    assert result == [{"source_ordinal": 0, "status": "failed", "row_committed": None,
        "error_type": "ConnectionError", "automatic_replay_allowed": False}]
    assert "ui_page_memory_projection_failed" in caplog.text and "private-" not in caplog.text


@pytest.mark.asyncio
async def test_expired_framework_page_owner_cannot_prepare_source_or_apply_response(checkpoint_harness):
    h = checkpoint_harness
    h.settings.database.postgres_memory_table = h.prefix + "_page"
    store = PostgresVectorMemoryStore(h.settings)
    await store.initialize()
    await start(h)
    values = {**page_arguments(), "session_id": h.session_id, "turn_id": h.binding.turn_id}
    try:
        class ExpireAfterResponse(Provider):
            async def embed_texts(self, texts):
                response = await super().embed_texts(texts)
                assert await h.store.renew_turn_execution(h.session_id, h.owner.lease_token, 0)
                return response

        provider = ExpireAfterResponse()
        service = MemoryRuntimeService(store, embedding_runtime_service=provider)
        with framework_owner_scope(h.owner.runtime_owner):
            with pytest.raises(ContinuationLeaseLostError):
                await service.write_page_memory(**values)
            with pytest.raises(ContinuationLeaseLostError):
                await service.write_page_memory(**values)
        identity = page_memory_id(h.session_id, h.binding.turn_id, "page-call", 0)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            receipt = store._page_projections.read(cur, identity)
        operation = await store.get_embedding_backfill_operation(receipt.embedding_operation_id)
        assert operation.status == "completed" and operation.applied_at is None
        assert await store.get_vector_record(identity) is None and len(provider.calls) == 1
        # An explicit independent maintenance application consumes the known
        # response; it does not revive the expired tool execution or its graph.
        assert await store.apply_embedding_backfill([operation]) == 1
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (store._page_projections.table, store._embedding_operations.table, h.settings.database.postgres_memory_table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["tool", "call", "session", "status", "none", "runner"])
async def test_page_projection_is_scoped_to_original_running_ui_tooljob(page_memory, change):
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.schemas.tool_job import ToolJobRecord

    h = page_memory
    h.settings.database.postgres_tool_job_table = h.settings.database.postgres_memory_table + "_jobs"
    h.settings.database.postgres_tool_artifact_table = h.settings.database.postgres_memory_table + "_art"
    jobs = PostgresToolJobStore(h.settings)
    await jobs.initialize()
    now = datetime.now(timezone.utc)
    values = dict(id="page-job", session_id="page-session", turn_id="page-turn", trace_id="page-trace",
        call_id="page-call", tool_key="ui-page-explorer", tool_name="UI Explorer", status="running",
        created_at=now, updated_at=now, started_at=now)
    changes = {"tool": {"tool_key": "another-tool"}, "call": {"call_id": "another-call"},
        "session": {"session_id": "another-session"}, "status": {"status": "completed"}, "none": {},
        "runner": {"tool_key": "ui-automation-runner"}}
    try:
        await jobs.save_job(ToolJobRecord(**{**values, **changes[change]}))
        original = await jobs.get_job("page-job")
        provider = Provider()
        service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
        if change not in {"none", "runner"}:
            with pytest.raises(ValueError, match="original ToolJob"):
                await service.write_page_memory(**page_arguments(), tool_job_id="page-job", source_tool_key="ui-page-explorer")
            assert not provider.calls
        else:
            assert (await service.write_page_memory(**page_arguments(), tool_job_id="page-job",
                source_tool_key="ui-automation-runner" if change == "runner" else "ui-page-explorer")).status == "completed"
        assert await jobs.get_job("page-job") == original
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (h.settings.database.postgres_tool_artifact_table, h.settings.database.postgres_tool_job_table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")


def page_projection_process(settings_data, window, entered, counter):
    async def run():
        store = PostgresVectorMemoryStore(Settings.model_validate(settings_data))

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

        if window == "source_transaction":
            record = store._page_projections.record
            blocked = multiprocessing.Event()

            def hold_transaction(cur, intent, row):
                record(cur, intent, row)
                entered.set()
                assert blocked.wait(90), "source transaction was not killed"

            store._page_projections.record = hold_transaction
        if window == "source_committed":
            prepare = store.prepare_page_memory

            async def prepared(intent):
                result = await prepare(intent)
                await pause()
                return result

            store.prepare_page_memory = prepared
        apply = store.apply_embedding_backfill

        async def applied(operations):
            if window == "response":
                await pause()
            result = await apply(operations)
            if window == "applied":
                await pause()
            return result

        store.apply_embedding_backfill = applied
        await MemoryRuntimeService(store, embedding_runtime_service=ProcessProvider()).write_page_memory(**page_arguments())

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["source_transaction", "source_committed", "invoking", "response", "applied"])
async def test_page_projection_strong_kill_reuses_frozen_source_and_response(page_memory, window):
    h = page_memory
    ctx = multiprocessing.get_context("spawn")
    entered, counter = ctx.Event(), ctx.Value("i", 0)
    child = ctx.Process(target=page_projection_process, args=(h.settings.model_dump(mode="json"), window, entered, counter))
    child.start()
    try:
        assert await asyncio.to_thread(entered.wait, 35), "page producer did not reach the requested boundary"
        child.kill()
        await asyncio.to_thread(child.join, 10)
        assert child.exitcode is not None and child.exitcode != 0

        class ReplacementProvider(Provider):
            async def embed_texts(self, texts):
                assert counter.value == 0, "replacement resent an existing provider invocation"
                return await super().embed_texts(texts)

        provider = ReplacementProvider()
        restarted = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), embedding_runtime_service=provider)
        result = await restarted.write_page_memory(**page_arguments())
        assert result.status == ("unknown" if window == "invoking" else "completed")
        assert counter.value + len(provider.calls) == 1
        before = physical_backfill_rows(h)
        assert await restarted.write_page_memory(**page_arguments()) == result
        assert physical_backfill_rows(h) == before and counter.value + len(provider.calls) == 1
    finally:
        if child.is_alive():
            child.kill()
        await asyncio.to_thread(child.join, 10)
        child.close()


@pytest.mark.asyncio
async def test_page_original_schema_and_digest_cannot_be_rewritten(page_memory):
    from src.schemas.page_memory_projection import PageMemoryReceipt

    h, provider = page_memory, Provider()
    result = await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        original = h.store._page_projections.read(cur, result.memory_id)
        invalid = original.model_dump(mode="json")
        invalid["intent"]["schema_version"] = True
        with pytest.raises(ValueError, match="integer"):
            PageMemoryReceipt.model_validate(invalid)
        invalid["intent"]["schema_version"] = 1
        invalid["intent"]["request"]["content"] = "private-drifted-content"
        cur.execute(f"UPDATE {h.store._page_projections.table} SET record=%s::jsonb WHERE memory_id=%s",
            (json.dumps(invalid), result.memory_id))
    with pytest.raises(ValueError, match="digest differs"):
        await MemoryRuntimeService(h.store, embedding_runtime_service=provider).write_page_memory(**page_arguments())
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_exploration_output_preserves_unknown_page_projection_across_invocations(page_memory, tmp_path):
    from unittest.mock import AsyncMock
    from src.core.config import get_settings

    h, provider = page_memory, Provider(unknown=True)
    explorer = object.__new__(UIExplorationService)
    explorer._settings = get_settings()
    explorer._artifact_root = tmp_path
    explorer._ui_graph_store = None
    explorer._memory_runtime_service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    explorer._playwright_runtime = SimpleNamespace(run=AsyncMock(return_value={"exit_code": 0,
        "stdout": json.dumps({"page_count": 1, "pages": [{"title": "private-title", "url": "https://example.test/private",
            "semantic_nodes": [{"locator": "private-selector"}]}]})}), close_session=AsyncMock())
    context = SimpleNamespace(session_id="page-session", turn_id="page-turn", trace_id="trace", call_id="page-call",
        tool_job_id="", tool_key="ui-page-explorer", context_bundle={})
    first = await explorer.explore({"url": "https://example.test/private"}, context)
    second = await explorer.explore({"url": "https://example.test/private"}, context)
    assert first["status"] == second["status"] == "success"  # structural exploration, not a QA verdict
    assert first["memory_projections"] == second["memory_projections"]
    result, = first["memory_projections"]
    assert result["status"] == "unknown" and result["row_committed"] is True
    assert first["memory_write_ids"] == second["memory_write_ids"] == [result["memory_id"]]
    assert len(provider.calls) == 1
    assert explorer._playwright_runtime.close_session.await_count == 2


@pytest.mark.asyncio
async def test_generic_backfill_cannot_reissue_a_drifted_page_as_a_new_revision(page_memory):
    h, provider = page_memory, Provider(unknown=True)
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    result = await service.write_page_memory(**page_arguments())
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET content='changed source', "
            "updated_at=updated_at+interval '1 second' WHERE id=%s", (result.memory_id,))
    provider.unknown = False
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged):
        await service.backfill_missing_embeddings(execute=True)
    assert len(provider.calls) == 1 and physical_backfill_rows(h) == before
    assert (await h.store.get_embedding_backfill_operation(result.embedding_operation_id)).status == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["backfill", "apply"])
async def test_saved_response_cannot_apply_to_page_metadata_drift_without_revision(page_memory, monkeypatch, entry):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)

    def fail(*_args, **_kwargs):
        raise ConnectionError("response persisted but application unavailable")

    with monkeypatch.context() as fault:
        fault.setattr(h.store, "_update_embeddings_sync", fail)
        with pytest.raises(ConnectionError):
            await service.write_page_memory(**page_arguments())
    identity = page_memory_id("page-session", "page-turn", "page-call", 0)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        receipt = h.store._page_projections.read(cur, identity)
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
            "jsonb_set(metadata,'{title}','\"changed\"'::jsonb) WHERE id=%s", (identity,))
    operation = await h.store.get_embedding_backfill_operation(receipt.embedding_operation_id)
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged):
        if entry == "backfill":
            await service.backfill_missing_embeddings(execute=True)
        else:
            await h.store.apply_embedding_backfill([operation])
    assert len(provider.calls) == 1 and physical_backfill_rows(h) == before


@pytest.mark.asyncio
async def test_applied_embedding_proof_cannot_mask_changed_original_page_fields(page_memory):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    result = await service.write_page_memory(**page_arguments())
    operation = await h.store.get_embedding_backfill_operation(result.embedding_operation_id)
    # Recreate the prior writer's missing source check: a physical drift was
    # captured by its embedding proof. That proof cannot replace the page source.
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
            "jsonb_set(metadata,'{title}','\"changed\"'::jsonb) WHERE id=%s", (result.memory_id,))
        cur.execute(f"SELECT *,embedding::text AS embedding FROM {h.settings.database.postgres_memory_table} WHERE id=%s", (result.memory_id,))
        changed = operation.model_copy(update={"applied_row_sha256": h.store._embedding_operations.row_hash(cur.fetchone())})
        cur.execute(f"UPDATE {h.store._embedding_operations.table} SET record=%s::jsonb WHERE operation_id=%s",
            (changed.model_dump_json(), operation.operation_id))
    before = physical_backfill_rows(h)
    with pytest.raises(MemoryBackfillSourceChanged):
        await service.write_page_memory(**page_arguments())
    assert physical_backfill_rows(h) == before and len(provider.calls) == 1


@pytest.mark.asyncio
async def test_unregistered_memory_revision_still_backfills_when_page_journal_exists(page_memory):
    h, provider = page_memory, Provider()
    service = MemoryRuntimeService(h.store, embedding_runtime_service=provider)
    await service.write_page_memory(**page_arguments())
    await h.store.write(MemoryWriteRequest(content="ordinary Memory revision", metadata={"memory_id": "ordinary-row"}))
    result = await service.backfill_missing_embeddings(execute=True)
    assert result["updated"] == 1 and len(provider.calls) == 2


@pytest.mark.asyncio
async def test_owner_expiry_between_page_source_and_invocation_blocks_provider(checkpoint_harness, monkeypatch):
    h = checkpoint_harness
    h.settings.database.postgres_memory_table = h.prefix + "_page"
    store = PostgresVectorMemoryStore(h.settings)
    await store.initialize()
    await start(h)
    prepare = store.prepare_page_memory

    async def expire_after_source(intent):
        result = await prepare(intent)
        assert await h.store.renew_turn_execution(h.session_id, h.owner.lease_token, 0)
        return result

    monkeypatch.setattr(store, "prepare_page_memory", expire_after_source)
    provider = Provider()
    try:
        with framework_owner_scope(h.owner.runtime_owner), pytest.raises(ContinuationLeaseLostError):
            await MemoryRuntimeService(store, embedding_runtime_service=provider).write_page_memory(
                **{**page_arguments(), "session_id": h.session_id, "turn_id": h.binding.turn_id})
        assert not provider.calls, "expired page owner was admitted to a new provider invocation"
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (store._page_projections.table, store._embedding_operations.table, h.settings.database.postgres_memory_table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")
