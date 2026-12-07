"""Resume the real ordinary wait through its original message recovery chain."""
import asyncio
from copy import deepcopy

import pytest

from src.runtime.framework_message_pending_reader import read_pending_message
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)
from tests.test_framework_approval_recovery import run_delivery


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_settled_ordinary_wait_recovers_original_graph_and_all_application_material(ordinary_pending_message, caplog):
    h = ordinary_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    original_task = await h.tasks.get(h.owner.id)
    original_jobs = deepcopy(h.pending_original_jobs)
    before_events = await h.store.list_events(h.session_id)
    candidate = await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=adapter.open_native_reader)
    tool_events = [event for event in before_events if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]
    assert len(tool_events) == 1 and tool_events[0].payload["tool_job_id"] == candidate.tool_materials[0].record.job_id
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=adapter.open_native_reader)
    if successor is None:
        rejection = next((record for record in reversed(caplog.records)
            if record.getMessage() == "framework_message_recovery_not_admitted"), None)
        assert successor is not None, ("Settled ordinary checkpoint still has no admitted native continuation; "
            f"recovery_reason={getattr(rejection, 'recovery_reason', None)!r}; "
            f"reason={getattr(rejection, 'reason', None)!r}")
    assert successor.operation == "message_recover" and successor.parent_task_id == h.owner.id
    assert await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=adapter.open_native_reader) == successor
    assert await h.tasks.get(h.owner.id) == original_task
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    await run_delivery(h, successor.id)
    completed = await h.tasks.get(successor.id)
    assert completed.status == "completed" and completed.result_status == "completed"
    assert await h.tasks.get(h.owner.id) == original_task
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == original_jobs
    assert h.effects == h.pending_original_effects and len(h.pending_requests) == 2
    budget = await h.calls.snapshot(h.binding)
    assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.stage == "completed"
    assert {record["input"]["value"] for record in snapshot.graph_state["tool_results"]} == {"A", "B"}
    assert len(snapshot.graph_state["tool_messages"]) == 2
    events = await h.store.list_events(h.session_id)
    assert next(event for event in events if event.id == tool_events[0].id) == tool_events[0]
    assert len([event for event in events if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]) == 2
    assert len([event for event in events if event.type == "runtime.turn_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]) == 1
    before_replay = (deepcopy(events), deepcopy(snapshot), len(h.pending_requests))
    await run_delivery(h, successor.id)
    assert (await h.store.list_events(h.session_id), await h.store.get_latest_snapshot(h.session_id), len(h.pending_requests)) == before_replay
