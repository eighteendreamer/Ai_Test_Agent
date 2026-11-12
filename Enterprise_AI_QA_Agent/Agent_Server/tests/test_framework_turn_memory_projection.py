from __future__ import annotations

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.application.context.memory_runtime_service import MemoryRuntimeService
from tests.test_agent_task_dispatch import harness
from tests.test_framework_application_projection import projection
from tests.test_framework_model_admission import admission
from tests.test_framework_message_stages import run, selected, stage
from tests.test_framework_graph_input_asset import expected_graph_stage_version


@pytest_asyncio.fixture
async def turn_memory_projection(projection):
    h = projection
    h.settings.deep_agents.checkpoint_schema = h.prefix + "_checkpoints"
    h.settings.database.postgres_memory_table = h.prefix + "_turn_memory"
    memory = PostgresVectorMemoryStore(h.settings)
    await memory.initialize()
    h.sessions._memory_runtime_service = MemoryRuntimeService(memory)
    try:
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(h.settings.database.postgres_memory_table, 'emb_ops')}")
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_memory_table}")


@pytest.mark.asyncio
async def test_framework_turn_memory_plan_has_per_request_execution_receipts(turn_memory_projection):
    h = turn_memory_projection
    original = await selected(h)
    response = await run(h, original)
    saved = await stage(h, original)

    from src.schemas.framework_projection_commit import (
        FrameworkTurnMemoryExecution,
        FrameworkTurnMemoryPlan,
        TURN_MEMORY_EXECUTION_KEY,
    )
    from src.runtime.framework_turn_memory_projection import MEMORY_COLUMNS, _row_hash

    plan = FrameworkTurnMemoryPlan.model_validate(saved.source_manifest["post_commit_memory_plan"])
    execution = FrameworkTurnMemoryExecution.model_validate(saved.source_manifest[TURN_MEMORY_EXECUTION_KEY])
    assert response.session.status.value == "completed"
    assert saved.schema_version == expected_graph_stage_version(saved, minimum=30)
    assert plan.schema_version == 2
    assert execution.binding_fingerprint == plan.binding_fingerprint
    assert execution.plan_asset_sha256 == plan.asset_sha256
    assert execution.runtime_result_asset_sha256 == plan.runtime_result_asset_sha256
    assert execution.source_snapshot_id == plan.source_snapshot_id
    assert execution.state == "completed"
    receipts = {item.request_id: item for item in execution.row_receipts}
    assert len(receipts) == len(execution.row_receipts) == len(plan.requests)
    assert set(receipts) == {item.request_id for item in plan.requests}
    assert {item.status for item in execution.row_receipts} == {"committed"}

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT {MEMORY_COLUMNS} FROM {h.settings.database.postgres_memory_table} "
            "WHERE session_id=%s ORDER BY id",
            (h.session_id,),
        )
        rows = {str(row["id"]): dict(row) for row in cur.fetchall()}
    assert set(rows) == {item.request_id for item in plan.requests}
    for item in plan.requests:
        receipt = receipts[item.request_id]
        assert receipt.ordinal == item.ordinal
        assert receipt.memory_id == item.request_id
        assert receipt.row_sha256 == _row_hash(rows[receipt.memory_id])
    events = await h.store.list_events(h.session_id)
    assert len([event for event in events if event.type == "memory.persisted"]) == 1


@pytest.mark.asyncio
async def test_memory_embedding_response_is_reused_after_row_write_failure(turn_memory_projection, monkeypatch):
    from types import SimpleNamespace

    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryPlan, TURN_MEMORY_EXECUTION_KEY

    h = turn_memory_projection

    class CountingEmbeddings:
        def __init__(self):
            self.calls = 0

        async def embed_texts(self, texts):
            self.calls += 1
            vector = [float(self.calls), 1.0]
            return SimpleNamespace(
                vectors=[vector for _ in texts],
                model_name="test-embedding",
                provider="test-provider",
                adapter="test-adapter",
                original_dimension=2,
                stored_dimension=2,
                embedding_version="test-v1",
                normalized=False,
            )

    embeddings = CountingEmbeddings()
    h.sessions._memory_runtime_service = MemoryRuntimeService(
        h.sessions._memory_runtime_service._memory_store,
        embedding_runtime_service=embeddings,
    )
    write = h.sessions._memory_runtime_service._memory_store.write
    fail_once = True

    async def fail_first_row(request, **kwargs):
        nonlocal fail_once
        if fail_once:
            fail_once = False
            raise ConnectionError("injected failure after embedding response")
        return await write(request, **kwargs)

    monkeypatch.setattr(h.sessions._memory_runtime_service._memory_store, "write", fail_first_row)
    task = await selected(h)
    response = await run(h, task)
    assert response.session.status.value == "completed"
    after_first_attempt = await stage(h, task)
    plan = FrameworkTurnMemoryPlan.model_validate(
        after_first_attempt.source_manifest["post_commit_memory_plan"]
    )
    assert embeddings.calls == 1

    await h.sessions._persist_turn_memory(
        session=await h.store.get_session(h.session_id),
        turn_id=h.binding.turn_id,
        trace_id="test-trace",
        user_message="ignored recovery input",
        assistant_message="ignored recovery output",
        tool_results=[],
        context_bundle={},
        fenced_write={"turn_lease_token": task.lease_token},
        framework_owner=task.runtime_owner,
    )

    recovered = await stage(h, task)
    execution = recovered.source_manifest[TURN_MEMORY_EXECUTION_KEY]
    assert embeddings.calls == len(plan.requests), "recovery repeated the first embedding request"
    first_request = plan.requests[0]
    first_receipt = next(
        item for item in execution["embedding_receipts"] if item["request_id"] == first_request.request_id
    )
    assert first_receipt["status"] == "completed"
    assert first_receipt["vector"] == [1.0, 1.0]
    point = await h.sessions._memory_runtime_service._memory_store.get_vector_record(first_request.request_id)
    assert point.embedding == [1.0, 1.0]


@pytest.mark.asyncio
async def test_unknown_embedding_outcome_is_reconciled_without_provider_replay(turn_memory_projection, caplog):
    from src.application.context.embedding_runtime_service import EmbeddingBatchResult
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryPlan, TURN_MEMORY_EXECUTION_KEY
    from src.schemas.memory import (
        MEMORY_EMBEDDING_OPERATION_ID_KEY,
        MEMORY_EMBEDDING_OPERATION_STATUS_KEY,
        MemorySearchRequest,
        MemoryWriteRequest,
    )

    h = turn_memory_projection
    caplog.set_level("INFO", logger="src.runtime.framework_turn_memory_projection")
    caplog.set_level("INFO", logger="src.application.context.memory_runtime_service")

    class FailingEmbeddings:
        def __init__(self):
            self.calls = 0
            self.inputs = []
            self.fail = True

        async def embed_texts(self, texts):
            self.calls += 1
            self.inputs.append(list(texts))
            if self.fail:
                raise ConnectionError("private-provider-response-material")
            return EmbeddingBatchResult(
                vectors=[[1.0, 0.0] for _ in texts],
                model_name="controlled-backfill",
                provider="test-provider",
                adapter="test-adapter",
                original_dimension=2,
                stored_dimension=2,
                latency_ms=1,
                normalized=False,
                embedding_version="test-v1",
            )

    embeddings = FailingEmbeddings()
    h.sessions._memory_runtime_service = MemoryRuntimeService(
        h.sessions._memory_runtime_service._memory_store,
        embedding_runtime_service=embeddings,
    )
    task = await selected(h)
    response = await run(h, task)
    assert response.session.status.value == "completed"
    saved = await stage(h, task)
    plan = FrameworkTurnMemoryPlan.model_validate(saved.source_manifest["post_commit_memory_plan"])
    execution = saved.source_manifest[TURN_MEMORY_EXECUTION_KEY]
    assert embeddings.calls == len(plan.requests)
    assert execution["state"] == "completed"
    assert len(execution["row_receipts"]) == len(plan.requests)
    assert {item["status"] for item in execution["embedding_receipts"]} == {"unknown"}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id,metadata FROM {h.settings.database.postgres_memory_table} WHERE id=ANY(%s)",
            ([item.request_id for item in plan.requests],),
        )
        rows = {row["id"]: row["metadata"] for row in cur.fetchall()}
    for item, embedding_receipt in zip(plan.requests, execution["embedding_receipts"]):
        assert rows[item.request_id][MEMORY_EMBEDDING_OPERATION_ID_KEY] == embedding_receipt["operation_id"]
        assert rows[item.request_id][MEMORY_EMBEDDING_OPERATION_STATUS_KEY] == "unknown"

    reconciliation = await h.sessions._memory_runtime_service.reconcile_turn_memory(task.runtime_owner)
    assert reconciliation.status == "unknown"
    assert set(reconciliation.unknown_request_ids) == {item.request_id for item in plan.requests}
    assert len(reconciliation.unknown_embedding_operation_ids) == len(plan.requests)
    states = [record for record in caplog.records
        if record.getMessage() == "framework_turn_memory_embedding_state_observed"]
    outcomes = [record for record in caplog.records
        if record.getMessage() == "framework_turn_memory_embedding_outcome_recorded"]
    assert len(states) == len(outcomes) == len(plan.requests)
    assert {record.status for record in states} == {"invoking"}
    assert {record.status for record in outcomes} == {"unknown"}
    assert all(record.operation_id for record in [*states, *outcomes])
    assert "private-provider-response-material" not in caplog.text

    points = await h.sessions._memory_runtime_service._memory_store.list_points(MemorySearchRequest(
        query="", session_id=h.session_id, top_k=50, day_window=0,
    ))
    formal_points = [point for point in points if point.id in {item.request_id for item in plan.requests}]
    assert len(formal_points) == len(plan.requests)
    assert all(MEMORY_EMBEDDING_OPERATION_ID_KEY not in point.metadata
        and MEMORY_EMBEDDING_OPERATION_STATUS_KEY not in point.metadata for point in formal_points)

    await h.sessions._persist_turn_memory(
        session=await h.store.get_session(h.session_id),
        turn_id=h.binding.turn_id,
        trace_id="test-trace",
        user_message="ignored recovery input",
        assistant_message="ignored recovery output",
        tool_results=[],
        context_bundle={},
        fenced_write={"turn_lease_token": task.lease_token},
        framework_owner=task.runtime_owner,
    )
    assert embeddings.calls == len(plan.requests), "recovery resent an unknown embedding operation"

    store = h.sessions._memory_runtime_service._memory_store
    legacy = await store.write(MemoryWriteRequest(
        content="legacy backfill content",
        summary="legacy backfill summary",
        metadata={
            MEMORY_EMBEDDING_OPERATION_ID_KEY: "caller-forged-operation-id",
            MEMORY_EMBEDDING_OPERATION_STATUS_KEY: "unknown",
        },
    ))
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT metadata FROM {h.settings.database.postgres_memory_table} WHERE id=%s",
            (legacy.id,),
        )
        legacy_metadata = cur.fetchone()["metadata"]
    assert MEMORY_EMBEDDING_OPERATION_ID_KEY not in legacy_metadata
    assert MEMORY_EMBEDDING_OPERATION_STATUS_KEY not in legacy_metadata
    preview = await h.sessions._memory_runtime_service.backfill_missing_embeddings(limit=10)
    assert preview["missing_total"] == len(plan.requests) + 1
    assert preview["backfillable_total"] == 1
    assert preview["withheld_operation_total"] == len(plan.requests)
    assert embeddings.calls == len(plan.requests)

    embeddings.fail = False
    backfill_result = await h.sessions._memory_runtime_service.backfill_missing_embeddings(
        limit=10, batch_size=10, execute=True,
    )
    assert embeddings.calls == len(plan.requests) + 1, "backfill resent an unresolved Turn Memory operation"
    assert embeddings.inputs[-1] == ["legacy backfill summary\nlegacy backfill content"]
    assert backfill_result["execute"] is True
    assert backfill_result["missing_total"] == len(plan.requests) + 1
    assert backfill_result["backfillable_total"] == 1
    assert backfill_result["withheld_operation_total"] == len(plan.requests)
    assert backfill_result["updated"] == 1
    assert await store.get_vector_record(legacy.id) is not None
