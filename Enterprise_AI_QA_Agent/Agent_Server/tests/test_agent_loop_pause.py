import asyncio
from contextlib import ExitStack
from types import SimpleNamespace

import pytest
from langgraph.graph import END, START, StateGraph

from src.application.runtime.agent_loop import AgentLoop
from src.application.runtime.turn_projection import snapshot_stage_for_state
from src.application.sessions.session_service import SessionService
from src.graph.builder import route_graph_entry
from src.graph.state import AgentGraphState
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.runtime.control import RuntimeControlRegistry
from src.schemas.session import SessionStatus


class _FinishingGraph:
    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.calls = 0
        self.last_result = None

    async def ainvoke(self, state):
        self.calls += 1
        self.started.set()
        await self.finish.wait()
        self.last_result = {
            **state,
            "model_tool_calls": [{"id": "call-1", "name": "lookup", "arguments": {}}],
            "tool_results": [{"call_id": "call-1", "status": "completed"}],
            "continue_loop": True,
            "termination_reason": "",
        }
        return self.last_result


class _WaitingToolGraph:
    def __init__(self):
        self.started = asyncio.Event()
        self.finish = asyncio.Event()

    async def ainvoke(self, state):
        self.started.set()
        await self.finish.wait()
        checkpoint = {
            "job_id": "tool-job-original",
            "call_id": "call-original",
            "tool_key": "workflow-router",
            "input": {"query": "original"},
            "child_session_ids": ["child-original"],
        }
        return {
            **state,
            "continue_loop": False,
            "termination_reason": "interrupted",
            "pending_turn": {
                "stage": "interrupted",
                "waiting_tool": checkpoint,
                "waiting_tools": [checkpoint],
            },
        }


def _state():
    return {
        "session_id": "pause-session",
        "turn_id": "pause-turn",
        "trace_id": "pause-trace",
        "user_message": "continue this task",
        "normalized_input": "continue this task",
        "runtime_messages": [{"role": "user", "content": "continue this task"}],
        "tool_results": [],
        "tool_messages": [],
        "pending_approvals": [],
        "event_log": [],
        "loop_iteration": 0,
        "max_iterations": 4,
        "continue_loop": False,
        "termination_reason": "",
        "model_tool_calls": [],
        "turn_token_usage": {},
    }


@pytest.mark.parametrize(
    ("resume_at", "expected"),
    [(None, "context_builder"), ("context_builder", "context_builder"),
     ("model_invoker", "model_invoker")],
)
def test_graph_resume_entry_uses_only_a_known_persisted_cursor(resume_at, expected):
    assert route_graph_entry({"resume_at": resume_at}) == expected


def test_graph_resume_entry_rejects_unknown_cursor_instead_of_restarting_the_turn():
    with pytest.raises(ValueError, match="unsupported paused graph cursor"):
        route_graph_entry({"resume_at": "tool_executor"})


@pytest.mark.asyncio
async def test_langgraph_resume_cursor_skips_context_reassembly():
    visited = []
    graph = StateGraph(AgentGraphState)
    graph.add_node("context_builder", lambda state: visited.append("context_builder") or state)
    graph.add_node("model_invoker", lambda state: visited.append("model_invoker") or state)
    graph.add_conditional_edges(
        START,
        route_graph_entry,
        {"context_builder": "context_builder", "model_invoker": "model_invoker"},
    )
    graph.add_edge("context_builder", "model_invoker")
    graph.add_edge("model_invoker", END)

    await graph.compile().ainvoke({"resume_at": "model_invoker"})

    assert visited == ["model_invoker"]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
async def test_resume_cursor_applies_to_one_graph_call_then_reassembles_context(streaming):
    control = RuntimeControlRegistry()
    visited = []
    model_calls = 0

    def context_builder(state):
        visited.append("context_builder")
        return state

    def model_invoker(state):
        nonlocal model_calls
        model_calls += 1
        visited.append("model_invoker")
        return {
            **state,
            "continue_loop": model_calls == 1,
            "termination_reason": "" if model_calls == 1 else "completed",
        }

    graph = StateGraph(AgentGraphState)
    graph.add_node("context_builder", context_builder)
    graph.add_node("model_invoker", model_invoker)
    graph.add_conditional_edges(
        START,
        route_graph_entry,
        {"context_builder": "context_builder", "model_invoker": "model_invoker"},
    )
    graph.add_edge("context_builder", "model_invoker")
    graph.add_edge("model_invoker", END)

    loop = AgentLoop(graph.compile(), control)
    with control.execution_scope("pause-session"):
        if streaming:
            events = [event async for event in loop.stream_turn(
                {**_state(), "resume_at": "model_invoker"},
            )]
            result = events[-1].payload
        else:
            result = await loop.run_turn({**_state(), "resume_at": "model_invoker"})

    assert visited == ["model_invoker", "context_builder", "model_invoker"]
    assert result["termination_reason"] == "completed"


@pytest.mark.asyncio
async def test_stream_turn_emits_a_distinct_pause_event_after_graph_operation_returns():
    control = RuntimeControlRegistry()
    graph = _FinishingGraph()
    loop = AgentLoop(graph, control)

    async def collect_events():
        return [event async for event in loop.stream_turn(_state())]

    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(collect_events())
        await asyncio.wait_for(graph.started.wait(), timeout=1)
        control.request_pause("pause-session", "stream pause")
        assert not execution.done()
        graph.finish.set()
        events = await asyncio.wait_for(execution, timeout=1)

    assert [event.type.value for event in events][-2:] == ["turn.paused", "runtime.turn_completed"]
    assert events[-1].payload["termination_reason"] == "paused"


@pytest.mark.asyncio
async def test_stream_turn_emits_interrupt_event_without_misclassifying_it_as_pause():
    control = RuntimeControlRegistry()
    graph = _FinishingGraph()
    loop = AgentLoop(graph, control)

    async def collect_events():
        return [event async for event in loop.stream_turn(_state())]

    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(collect_events())
        await asyncio.wait_for(graph.started.wait(), timeout=1)
        control.request_interrupt("pause-session", "stream stop")
        assert not execution.done()
        graph.finish.set()
        events = await asyncio.wait_for(execution, timeout=1)

    assert [event.type.value for event in events][-2:] == [
        "turn.interrupted", "runtime.turn_completed"
    ]
    assert events[-2].payload["reason"] == "stream stop"
    assert events[-1].payload["termination_reason"] == "interrupted"
    assert not any(event.type.value == "turn.paused" for event in events)
    assert graph.last_result["termination_reason"] == "interrupted"
    assert graph.last_result["control_state"] == "interrupted"


def test_paused_graph_state_projects_to_a_distinct_resumable_snapshot_stage():
    assert snapshot_stage_for_state({
        "termination_reason": "paused",
        "pending_approvals": [],
        "pending_turn": {"stage": "paused"},
    }) == "paused"


def test_paused_runtime_result_is_resumable_and_not_an_interruption():
    runtime_result = SimpleNamespace(
        state={"termination_reason": "paused", "model_response_summary": {}},
        approvals=[],
        snapshot=SimpleNamespace(stage="paused"),
        pending_turn={"stage": "paused", "resume_at": "model_invoker"},
    )
    service = object.__new__(SessionService)

    assert service._session_status_from_runtime_result(runtime_result) is SessionStatus.paused
    assert service._control_state_from_runtime_result(runtime_result) == "paused"
    PostgresAgentTaskStore._assert_resume_checkpoint(
        {"metadata": {"pending_turn": runtime_result.pending_turn}},
        {
            "id": "paused-snapshot",
            "stage": "paused",
            "graph_state": {"turn_id": "pause-turn", "context_bundle": {}},
        },
        reference_id="paused-snapshot",
        turn_id="pause-turn",
    )


@pytest.mark.asyncio
async def test_pause_waits_for_current_graph_operation_and_saves_resume_cursor():
    control = RuntimeControlRegistry()
    graph = _FinishingGraph()
    loop = AgentLoop(graph, control)

    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(loop.run_turn(_state()))
        await asyncio.wait_for(graph.started.wait(), timeout=1)
        control.request_pause("pause-session", "operator requested pause")

        assert not execution.done(), "pause must not cancel the current graph operation"
        graph.finish.set()
        result = await asyncio.wait_for(execution, timeout=1)

    assert graph.calls == 1
    assert result["termination_reason"] == "paused"
    assert result["control_state"] == "paused"
    assert result["continue_loop"] is False
    assert result["pause_reason"] == "operator requested pause"
    assert result["resume_at"] == "model_invoker"
    assert result["pending_turn"]["stage"] == "paused"
    assert result["pending_turn"]["resume_at"] == "model_invoker"
    assert result["tool_results"] == [{"call_id": "call-1", "status": "completed"}]
    assert not control.is_pause_requested("pause-session")


@pytest.mark.asyncio
async def test_pause_preserves_a_durable_waiting_tool_checkpoint():
    control = RuntimeControlRegistry()
    graph = _WaitingToolGraph()
    loop = AgentLoop(graph, control)
    checkpoint = {
        "job_id": "tool-job-original",
        "call_id": "call-original",
        "tool_key": "workflow-router",
        "input": {"query": "original"},
        "child_session_ids": ["child-original"],
    }

    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(loop.run_turn(_state()))
        await asyncio.wait_for(graph.started.wait(), timeout=1)
        control.request_pause("pause-session", "pause parent after durable tool handoff")
        graph.finish.set()
        result = await asyncio.wait_for(execution, timeout=1)

    assert result["termination_reason"] == "paused"
    assert result["resume_at"] == "model_invoker"
    assert result["pending_turn"]["stage"] == "paused"
    assert result["pending_turn"]["waiting_tool"] == checkpoint
    assert result["pending_turn"]["waiting_tools"] == [checkpoint]


@pytest.mark.asyncio
async def test_graph_boundary_refreshes_a_durable_pause_request_from_another_process():
    control = RuntimeControlRegistry()
    graph = _FinishingGraph()
    loop = AgentLoop(graph, control)
    request = {"paused": False, "reads": 0}

    async def read_pause_request():
        request["reads"] += 1
        return request["paused"], "pause stored by another API process"

    control.register_pause_probe("pause-session", read_pause_request)
    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(loop.run_turn(_state()))
        await asyncio.wait_for(graph.started.wait(), timeout=1)
        request["paused"] = True
        graph.finish.set()
        result = await asyncio.wait_for(execution, timeout=1)
    control.unregister_pause_probe("pause-session", read_pause_request)

    assert request["reads"] == 2
    assert graph.calls == 1
    assert result["termination_reason"] == "paused"
    assert result["pause_reason"] == "pause stored by another API process"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True], ids=["invoke", "stream"])
@pytest.mark.parametrize("after_graph", [False, True], ids=["before", "after"])
@pytest.mark.parametrize("paused", [False, True], ids=["clear", "pause"])
async def test_interrupt_during_pause_read_wins_at_same_graph_boundary(streaming, after_graph, paused):
    control = RuntimeControlRegistry()
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def read_pause_request():
        if bool(calls) == after_graph:
            entered.set()
            await release.wait()
            return paused, "durable pause"
        return False, ""

    async def operation(state):
        calls.append(state["turn_id"])
        return {"continue_loop": paused, "termination_reason": "" if paused else "completed"}

    graph = StateGraph(AgentGraphState)
    graph.add_node("operation", operation)
    graph.add_edge(START, "operation")
    graph.add_edge("operation", END)
    loop = AgentLoop(graph.compile(), control)

    async def run():
        if streaming:
            return [event async for event in loop.stream_turn(_state())]
        return await loop.run_turn(_state())

    control.register_pause_probe("pause-session", read_pause_request)
    with control.execution_scope("pause-session"):
        execution = asyncio.create_task(run())
        try:
            await asyncio.wait_for(entered.wait(), timeout=2)
            control.request_interrupt("pause-session", "stop at boundary")
        finally:
            release.set()
        result = await asyncio.wait_for(execution, timeout=2)
    control.unregister_pause_probe("pause-session", read_pause_request)

    assert calls == (["pause-turn"] if after_graph else [])
    if streaming:
        assert [event.type.value for event in result] == [
            "turn.started", "turn.interrupted", "runtime.turn_completed",
        ]
        assert result[1].payload["reason"] == "stop at boundary"
        assert result[-1].payload["termination_reason"] == "interrupted"
    else:
        assert result["termination_reason"] == "interrupted"
        assert result["control_state"] == "interrupted"
        assert result["interrupt_reason"] == "stop at boundary"
        assert result["pending_turn"]["stage"] == "interrupted"
        assert result["continue_loop"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("already_interrupted", [False, True])
async def test_boundary_reads_pause_unless_interrupt_is_already_known(already_interrupted):
    control = RuntimeControlRegistry()
    graph = _FinishingGraph()
    loop = AgentLoop(graph, control)

    async def unavailable():
        raise ConnectionError("pause read failed")

    control.register_pause_probe("pause-session", unavailable)
    with control.execution_scope("pause-session"):
        if already_interrupted:
            control.request_interrupt("pause-session", "stop before probe")
            result = await loop.run_turn(_state())
            assert result["termination_reason"] == "interrupted"
            assert result["interrupt_reason"] == "stop before probe"
        else:
            with pytest.raises(ConnectionError, match="pause read failed"):
                await loop.run_turn(_state())
    control.unregister_pause_probe("pause-session", unavailable)
    assert graph.calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["execution", "probe", "reregister"])
@pytest.mark.parametrize("old_requested", [False, True])
async def test_late_pause_read_cannot_control_replacement_or_start_work(change, old_requested, caplog):
    control = RuntimeControlRegistry()
    entered, release = asyncio.Event(), asyncio.Event()
    graph = _FinishingGraph()
    graph.finish.set()
    loop = AgentLoop(graph, control)

    async def old_probe():
        if entered.is_set():
            return True, "new request"
        entered.set()
        await release.wait()
        return old_requested, "old request"

    async def new_probe():
        return True, "new request"

    control.register_pause_probe("pause-session", old_probe)
    with ExitStack() as scopes:
        scopes.enter_context(control.execution_scope("pause-session"))
        previous = asyncio.create_task(loop.run_turn(_state()))
        await asyncio.wait_for(entered.wait(), timeout=2)
        if change == "execution":
            scopes.close()
            scopes.enter_context(control.execution_scope("pause-session"))
            control.request_pause("pause-session", "new request")
        else:
            control.unregister_pause_probe("pause-session", old_probe)
            control.register_pause_probe("pause-session", old_probe if change == "reregister" else new_probe)

        release.set()
        with pytest.raises(RuntimeError, match="Pause probe lost its active execution or registration"):
            await asyncio.wait_for(previous, timeout=2)
        assert graph.calls == 0
        assert control.is_pause_requested("pause-session") is (change == "execution")
        assert await control.refresh_pause_request("pause-session")
        assert control.get_pause_reason("pause-session") == "new request"
        assert "runtime_pause_probe_stale" in caplog.messages
    assert not control.is_pause_requested("pause-session")


@pytest.mark.asyncio
async def test_paused_session_releases_automatic_session_resources():
    cleanup_calls = []

    class _SessionResources:
        async def cleanup_session(self, session_id, *, reason):
            cleanup_calls.append((session_id, reason))
            return []

    service = object.__new__(SessionService)
    service._session_resource_service = _SessionResources()
    session = SimpleNamespace(
        id="pause-resource-session",
        status=SessionStatus.paused,
        snapshot_count=1,
        metadata={"control": {"preserve_resources": False}},
    )

    await service._cleanup_session_resources_if_terminal(session)

    assert cleanup_calls == [("pause-resource-session", "session_paused")]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "control_state"),
    [(SessionStatus.paused, "paused"), (SessionStatus.running, "pause_requested")],
)
async def test_new_input_is_rejected_while_pause_is_pending_or_persisted(status, control_state):
    service = object.__new__(SessionService)
    session = SimpleNamespace(
        status=status,
        metadata={"control": {"control_state": control_state}},
    )
    execution_request = SimpleNamespace(routing_decision=SimpleNamespace(
        queue_behavior="enqueue_if_busy",
        interrupt_policy="wait_for_active_turn",
    ))

    with pytest.raises(ValueError, match="paused|pause is pending"):
        await service._handle_busy_submission(session, SimpleNamespace(), execution_request)
