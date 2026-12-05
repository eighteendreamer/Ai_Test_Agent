"""Original native task identity is captured before domain dispatch, never guessed."""
import asyncio
import json
import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.runtime.execution_context import framework_owner_scope
from src.runtime.store import ContinuationLeaseLostError
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)
from tests.test_framework_approval_runtime import runtime_harness, continuation_harness, claim_decision

KEY = "framework_native_task"

@pytest.fixture(autouse=True)
def original_dispatch_observations(monkeypatch):
    captured, rejected = [], []
    original = ToolJobService.assert_dispatch_authority
    async def observe(self, job_id):
        job = await self.get_job(job_id)
        if job.turn_id.startswith("ordinary-wait-"):
            captured.append(job.model_copy(deep=True))
            if KEY in job.metadata:
                for changed in ("graph_task_id", "source_message_id", "arguments", "remove"):
                    candidate = job.model_copy(deep=True)
                    if changed == "remove":
                        candidate.metadata.pop(KEY)
                    else:
                        candidate.metadata[KEY][changed] = {"value": "changed"} if changed == "arguments" else "changed"
                    with pytest.raises(ContinuationLeaseLostError, match="native task"):
                        await self._store.save_job(candidate)
                    assert await self.get_job(job_id) == job
                    rejected.append((job_id, changed))
                with pytest.raises(ContinuationLeaseLostError, match="native task"):
                    await self._store.observe_job_output(job_id, output_payload={}, observation={},
                        metadata={KEY: {"graph_task_id": "changed"}})
                assert await self.get_job(job_id) == job
                rejected.append((job_id, "output_merge"))
        await original(self, job_id)
    monkeypatch.setattr(ToolJobService, "assert_dispatch_authority", observe)
    return captured, rejected

@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_original_task_is_durable_before_effect_and_matches_official_pending_task(ordinary_pending_message, original_dispatch_observations, tmp_path):
    h = ordinary_pending_message
    captured, rejected = original_dispatch_observations
    assert len(captured) == 2
    assert all(KEY in job.metadata for job in captured), "Native task identity was not durably captured before dispatch"
    from src.schemas.framework_native_task import FrameworkNativeToolTask
    from src.schemas.framework_approval import framework_tool_call_id
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    async with adapter.open_native_reader(h.pending_graph_input, source=h.pending_source) as (graph, saver):
        snapshot = await graph.aget_state({"configurable": {"thread_id": h.binding.thread_id}}, subgraphs=True)
    from langchain_core.messages import AIMessage
    source_message = next(message for message in reversed(snapshot.values["messages"]) if isinstance(message, AIMessage))
    tasks = {task.id: task for task in snapshot.tasks}
    assert len(tasks) == 2
    originals = {job["id"]: job for job in h.pending_original_jobs}
    for job in captured:
        position = FrameworkNativeToolTask.model_validate(job.metadata[KEY])
        assert position.graph_task_id in tasks and tasks[position.graph_task_id].name == "tools"
        assert position.binding_fingerprint == h.binding.fingerprint and position.thread_id == h.binding.thread_id
        assert position.checkpoint_namespace == "" and position.tool_name == job.tool_key
        assert position.source_message_id == source_message.id
        assert position.arguments == job.input_payload and position.tool_call_id == job.input_payload["value"]
        assert framework_tool_call_id(h.binding, position) == job.call_id
        assert originals[job.id]["metadata"][KEY] == job.metadata[KEY]
        assert job.started_at is not None and job.status.value == "running"
    assert len(rejected) == 10 and len(h.pending_requests) == 1 and len(h.effects) == 2
    (tmp_path / "native-task-originals.json").write_text(json.dumps({
        "originals_before_dispatch": [{"job_id": job.id, "status": job.status.value,
            "started_at": job.started_at.isoformat(), "native_task": job.metadata[KEY]} for job in captured],
        "official_pending_task_ids": sorted(tasks), "rejected_metadata_changes": len(rejected),
        "source_model_requests": len(h.pending_requests), "source_effect_count": len(h.effects),
        "continuation_admission_implemented": False}, indent=2), encoding="utf-8")

@pytest.mark.asyncio
async def test_legacy_job_is_not_retrofitted_by_repeated_create_or_replacement(runtime_harness):
    from src.schemas.framework_native_task import FrameworkNativeToolTask
    from src.schemas.framework_approval import FrameworkToolCallIdentity
    h = runtime_harness
    task = await claim_decision(h)
    original = await h.jobs.get_job(h.proposals["B"].job.id)
    assert KEY not in original.metadata
    link = h.proposals["B"].link
    position = FrameworkNativeToolTask(**link.model_dump(include=set(FrameworkToolCallIdentity.model_fields)),
        graph_task_id=link.graph_task_id, thread_id=h.binding.thread_id, binding_fingerprint=h.binding.fingerprint)
    candidate = original.model_copy(deep=True)
    candidate.metadata[KEY] = position.model_dump(mode="json")
    with framework_owner_scope(task.runtime_owner):
        assert await h.job_store.create_job_if_absent(candidate) == original
        with pytest.raises(ContinuationLeaseLostError, match="native task"):
            await h.job_store.save_job(candidate)
        from src.infrastructure.postgres_runtime import postgres_connect
        def claim_with_changed_position():
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                return h.job_store.claim_job_execution_in_transaction(cur, original.id,
                    metadata={KEY: position.model_dump(mode="json")})
        with pytest.raises(ContinuationLeaseLostError, match="native task"):
            await asyncio.to_thread(claim_with_changed_position)
    assert await h.jobs.get_job(original.id) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["binding_fingerprint", "thread_id", "tool_name", "arguments", "format_version", "call_id"])
async def test_foreign_or_unreviewed_position_cannot_create_or_dispatch(runtime_harness, changed):
    from src.schemas.framework_native_task import FrameworkNativeToolTask
    from src.schemas.framework_approval import FrameworkToolCallIdentity, framework_tool_call_id
    from src.schemas.tool_runtime import ModelToolCall
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from tests.test_framework_tool_bridge import state_for
    h = runtime_harness
    task = await claim_decision(h)
    link = h.proposals["B"].link
    position = FrameworkNativeToolTask(**link.model_dump(include=set(FrameworkToolCallIdentity.model_fields)),
        graph_task_id=link.graph_task_id, thread_id=h.binding.thread_id, binding_fingerprint=h.binding.fingerprint)
    call = ModelToolCall(id="foreign-call" if changed == "call_id" else framework_tool_call_id(h.binding, link),
        name=link.tool_name, arguments=link.arguments)
    if changed != "call_id":
        position = position.model_copy(update={changed: {"value": "changed"} if changed == "arguments" else "changed"})
    context = h.runtime._deep_agent_governance_context(state_for(h))
    before = await h.jobs.list_jobs(h.session_id)
    with framework_owner_scope(task.runtime_owner), pytest.raises(FrameworkApprovalRecoveryRequired):
        await h.runtime._tool_governance_service.execute(call, context, native_task=position)
    assert await h.jobs.list_jobs(h.session_id) == before and h.effects == []

def test_public_context_does_not_manufacture_native_position():
    context = ToolExecutionContext(session_id="s", turn_id="t", trace_id="trace", user_message="inspect",
        normalized_input="inspect", context_bundle={KEY: {"graph_task_id": "forged"}})
    assert KEY not in context.job_metadata()

@pytest.mark.parametrize("changed", ["format_version", "unknown", "graph_task_id"])
def test_native_task_schema_rejects_unreviewed_or_missing_identity(changed):
    from pydantic import ValidationError
    from src.schemas.framework_native_task import FrameworkNativeToolTask
    value = dict(checkpoint_namespace="", source_message_id="source", tool_call_id="call", tool_name="inspect",
        arguments={}, graph_task_id="task", thread_id="thread", binding_fingerprint="a" * 64)
    value[changed] = {"format_version": "future", "unknown": True, "graph_task_id": ""}[changed]
    with pytest.raises(ValidationError):
        FrameworkNativeToolTask.model_validate(value)
