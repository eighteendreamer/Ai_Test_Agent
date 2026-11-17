"""Native task failures must survive every ordinary graph execution entry."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from langgraph.types import PregelTask, StateSnapshot

from src.application.deep_agents.result_projection import DeepAgentRuntimeError
from src.application.runtime.framework_graph_invocation import invoke_and_audit_framework_graph


def failed_snapshot(*, nested):
    failed = PregelTask("failed-task", "model", (), "fixture-private-provider-error", (), None, None)
    state = StateSnapshot(values={}, next=(), config={}, metadata={}, created_at=None,
        parent_config=None, tasks=(failed,), interrupts=())
    if nested:
        task = PregelTask("parent-task", "tools", (), None, (), state, None)
        return state._replace(tasks=(task,))
    return state


@pytest.mark.asyncio
@pytest.mark.parametrize("event_stream", [False, True])
@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("invoke_input", [None, {"messages": ["new input"]}])
async def test_failed_native_task_is_rejected_before_invocation(
        event_stream, nested, invoke_input, caplog):
    state = failed_snapshot(nested=nested)
    agent = SimpleNamespace(aget_state=AsyncMock(return_value=state),
        ainvoke=AsyncMock(side_effect=AssertionError("Failed native task reached graph execution")))
    stream = AsyncMock(side_effect=AssertionError("Failed native task reached event-stream execution"))
    config = {"configurable": {"thread_id": "original-thread"}}
    owner = SimpleNamespace(binding=SimpleNamespace(binding_id="original-binding"), task_id="original-task",
        attempt_id="original-attempt")
    with pytest.raises(DeepAgentRuntimeError, match="retry.*reconciliation"):
        await invoke_and_audit_framework_graph(agent=agent, invoke_input=invoke_input, invoke_config=config,
            checkpointer=object(), execution_owner=owner, model_call_policy=None, execution_deadline=None,
            invoke_with_events=stream if event_stream else None)
    agent.aget_state.assert_awaited_once_with(config, subgraphs=True)
    agent.ainvoke.assert_not_awaited()
    stream.assert_not_awaited()
    assert agent.aget_state.return_value is state
    record, = [item for item in caplog.records if item.getMessage() == "framework_graph_execution_requires_reconciliation"]
    assert record.binding_id == "original-binding" and record.task_id == "original-task"
    assert record.recovery_reason == "native_task_error"
    assert "fixture-private-provider-error" not in repr(record.__dict__)
