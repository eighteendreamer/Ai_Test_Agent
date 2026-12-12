import asyncio
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from langgraph.graph import END, START, StateGraph

from src.application.permissions.permission_service import PermissionService
from src.application.runtime.runtime_service import RuntimeService
from src.domain.models import SessionRecord
from src.graph.builder import route_graph_entry
from src.graph.nodes.finalizer import build_finalizer_node
from src.graph.nodes.responder import responder
from src.graph.nodes.tool_executor import build_tool_executor_node
from src.graph.state import AgentGraphState
from src.registry.tools import ToolRegistry
from src.runtime.control import RuntimeControlRegistry
from src.schemas.session import (
    ExecutionRequest,
    RuntimeMode,
    SessionMode,
    SessionStatus,
)
from src.schemas.tool_runtime import ToolExecutionRecord


class _ModelRuntimeStub:
    def get_model_config(self, model_key):
        return None

    def get_default_model_config(self):
        return None

    @asynccontextmanager
    async def stream_handler(self, handler):
        yield


class _BlockingFirstToolRuntime:
    def __init__(self):
        self.first_started = asyncio.Event()
        self.release_first = asyncio.Event()
        self.call_ids = []
        self.contexts = []

    async def execute(self, tool, call, context):
        self.call_ids.append(call.id)
        self.contexts.append(context)
        if call.id == "call-1":
            self.first_started.set()
            await self.release_first.wait()
        return ToolExecutionRecord(
            call_id=call.id,
            tool_key=tool.key,
            tool_name=tool.name,
            status="completed",
            summary=f"Completed {call.id}.",
            input=call.arguments,
            output={"ok": True},
        )


def _emit_two_tool_calls(state: AgentGraphState) -> AgentGraphState:
    calls = [
        {"id": "call-1", "name": "workflow-router", "arguments": {"query": "first"}},
        {"id": "call-2", "name": "workflow-router", "arguments": {"query": "second"}},
    ]
    state["available_tool_keys"] = ["workflow-router"]
    state["model_visible_tool_keys"] = ["workflow-router"]
    state["allowed_tool_keys"] = ["workflow-router"]
    state["model_tool_calls"] = calls
    state["assistant_tool_call_message"] = {
        "role": "assistant",
        "content": "I will route both requests.",
        "tool_calls": calls,
    }
    return state


def _graph(tool_executor):
    graph = StateGraph(AgentGraphState)
    graph.add_node("model_output_stub", _emit_two_tool_calls)
    graph.add_node("tool_executor", tool_executor)
    graph.add_node("finalizer", build_finalizer_node(model_runtime_service=None))
    graph.add_node("responder", responder)
    graph.add_edge(START, "model_output_stub")
    graph.add_edge("model_output_stub", "tool_executor")
    graph.add_edge("tool_executor", "finalizer")
    graph.add_edge("finalizer", "responder")
    graph.add_edge("responder", END)
    return graph.compile()


def _session(session_id: str) -> SessionRecord:
    now = datetime.now(UTC)
    return SessionRecord(
        id=session_id,
        title="Interrupt tool call regression",
        status=SessionStatus.idle,
        session_mode=SessionMode.normal,
        runtime_mode=RuntimeMode.interactive,
        mode_key="default",
        created_at=now,
        updated_at=now,
    )


def _request(session_id: str) -> ExecutionRequest:
    return ExecutionRequest(
        turn_id="turn-p0-23",
        trace_id="trace-p0-23",
        session_id=session_id,
        user_message="Route two requests.",
        normalized_input="Route two requests.",
        mode_key="default",
        model_key="test-model",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["operator requested stop", ""])
async def test_interrupt_between_tool_calls_skips_later_call_and_closes_model_protocol(reason):
    session_id = "session-p0-23"
    registry = ToolRegistry()
    tool_runtime = _BlockingFirstToolRuntime()
    control = RuntimeControlRegistry()
    tool_executor = build_tool_executor_node(
        registry,
        PermissionService(),
        tool_runtime,
        runtime_control=control,
    )
    runtime = RuntimeService(
        graph=_graph(tool_executor),
        model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=tool_runtime,
        tool_registry=registry,
        runtime_control=control,
    )

    execution = asyncio.create_task(runtime.execute_turn(_session(session_id), _request(session_id)))
    await asyncio.wait_for(tool_runtime.first_started.wait(), timeout=1)
    runtime.request_interrupt(session_id, reason)
    tool_runtime.release_first.set()
    result = await asyncio.wait_for(execution, timeout=1)

    assert tool_runtime.call_ids == ["call-1"]
    assert tool_runtime.contexts[0].turn_id == "turn-p0-23"
    assert tool_runtime.contexts[0].trace_id == "trace-p0-23"
    assert result.state["termination_reason"] == "interrupted"
    assert result.snapshot.stage == "interrupted"
    assert not any(event.type == "graph.execution_completed" for event in result.events)

    assistant_call_ids = [
        call["id"] for call in result.state["assistant_tool_call_message"]["tool_calls"]
    ]
    tool_message_ids = [message["tool_call_id"] for message in result.state["tool_messages"]]
    assert tool_message_ids == assistant_call_ids == ["call-1", "call-2"]
    assert [
        message["tool_call_id"]
        for message in result.snapshot.graph_state["runtime_messages"]
        if message.get("role") == "tool"
    ] == assistant_call_ids
    assert [
        message["tool_call_id"] for message in result.snapshot.graph_state["tool_messages"]
    ] == assistant_call_ids
    assert [
        message["tool_call_id"] for message in result.pending_turn["tool_messages"]
    ] == assistant_call_ids
    assert [
        message["tool_call_id"]
        for message in result.pending_turn["runtime_messages"]
        if message.get("role") == "tool"
    ] == assistant_call_ids

    skipped = next(item for item in result.state["tool_results"] if item["call_id"] == "call-2")
    assert skipped["status"] == "failed"
    assert skipped["output"]["error"] == "tool_call_interrupted"
    assert any(
        event.type == "tool.execution_skipped"
        and event.payload["call_id"] == "call-2"
        for event in result.events
    )
    # The durable snapshot retains the reason; process control only owns the
    # invocation that has now returned, not the session's historical state.
    assert result.state["interrupt_reason"] == reason
    assert control.is_interrupt_requested(session_id) is False


@pytest.mark.asyncio
async def test_pause_waits_for_current_graph_operation_and_persists_distinct_snapshot():
    session_id = "session-pause-boundary"
    registry = ToolRegistry()
    tool_runtime = _BlockingFirstToolRuntime()
    control = RuntimeControlRegistry()
    tool_executor = build_tool_executor_node(
        registry,
        PermissionService(),
        tool_runtime,
        runtime_control=control,
    )
    runtime = RuntimeService(
        graph=_graph(tool_executor),
        model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=tool_runtime,
        tool_registry=registry,
        runtime_control=control,
    )

    execution = asyncio.create_task(runtime.execute_turn(_session(session_id), _request(session_id)))
    await asyncio.wait_for(tool_runtime.first_started.wait(), timeout=1)
    runtime.request_pause(session_id, "operator requested pause")
    assert not execution.done(), "pause must leave the in-flight tool operation running"
    tool_runtime.release_first.set()
    result = await asyncio.wait_for(execution, timeout=1)

    assert tool_runtime.call_ids == ["call-1", "call-2"]
    assert result.state["termination_reason"] == "paused"
    assert result.state["control_state"] == "paused"
    assert result.snapshot.stage == "paused"
    assert result.pending_turn["stage"] == "paused"
    assert result.pending_turn["resume_at"] == "model_invoker"
    assert result.snapshot.graph_state["tool_results"] == result.state["tool_results"]
    restored = runtime._state_from_snapshot(_session(session_id), result.snapshot)
    assert restored["resume_at"] == "model_invoker"
    assert any(event.type == "turn.paused" for event in result.events)
    assert not any(event.type == "turn.interrupted" for event in result.events)
    assert control.is_pause_requested(session_id) is False


@pytest.mark.asyncio
async def test_resume_turn_uses_persisted_pause_cursor_and_original_tool_results():
    session_id = "session-resume-pause-cursor"
    registry = ToolRegistry()
    tool_runtime = _BlockingFirstToolRuntime()
    pause_control = RuntimeControlRegistry()
    pause_runtime = RuntimeService(
        graph=_graph(build_tool_executor_node(
            registry,
            PermissionService(),
            tool_runtime,
            runtime_control=pause_control,
        )),
        model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=tool_runtime,
        tool_registry=registry,
        runtime_control=pause_control,
    )
    execution = asyncio.create_task(pause_runtime.execute_turn(_session(session_id), _request(session_id)))
    await asyncio.wait_for(tool_runtime.first_started.wait(), timeout=1)
    pause_runtime.request_pause(session_id, "persist before resume")
    tool_runtime.release_first.set()
    paused = await asyncio.wait_for(execution, timeout=1)
    assert paused.snapshot.stage == "paused"

    context_builder_calls = []
    model_inputs = []

    def context_builder(state):
        context_builder_calls.append(state.get("turn_id"))
        return state

    def model_invoker(state):
        model_inputs.append({
            "resume_at": state.get("resume_at"),
            "tool_results": list(state.get("tool_results") or []),
        })
        return {
            **state,
            "model_tool_calls": [],
            "model_response_text": "continued from the saved checkpoint",
            "continue_loop": False,
        }

    graph = StateGraph(AgentGraphState)
    graph.add_node("context_builder", context_builder)
    graph.add_node("model_invoker", model_invoker)
    graph.add_node("finalizer", build_finalizer_node(model_runtime_service=None))
    graph.add_conditional_edges(
        START,
        route_graph_entry,
        {"context_builder": "context_builder", "model_invoker": "model_invoker"},
    )
    graph.add_edge("context_builder", "model_invoker")
    graph.add_edge("model_invoker", "finalizer")
    graph.add_edge("finalizer", END)
    resume_runtime = RuntimeService(
        graph=graph.compile(),
        model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=tool_runtime,
        tool_registry=registry,
        runtime_control=RuntimeControlRegistry(),
    )

    async def attach_no_resources(state):
        return None

    resume_runtime._attach_session_resources = attach_no_resources
    resumed = await resume_runtime.resume_turn(
        _session(session_id),
        paused.snapshot,
        "continue after pause",
    )

    assert context_builder_calls == []
    assert model_inputs == [{
        "resume_at": "model_invoker",
        "tool_results": paused.state["tool_results"],
    }]
    assert resumed.output_text == "continued from the saved checkpoint"
    assert resumed.snapshot.stage == "completed"


def _no_native_continuation():
    return {"framework_graph_input": None, "continue_from_checkpoint": False,
        "framework_pending_tool_materials": (), "framework_completed_model_response": None,
        "framework_ready_model_call": None, "framework_pending_event_log": None,
        "framework_child_pause_projection": None}


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["execute_turn", "resume_turn", "resume_after_approval"])
@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
async def test_runtime_control_scope_releases_all_entry_points(monkeypatch, entry, outcome):
    """Controlled entry-point contract; not a model/provider failure reproduction."""
    control = RuntimeControlRegistry()
    runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(),
                             tool_runtime_service=object(), tool_registry=ToolRegistry(),
                             runtime_control=control)
    session = _session("scope-entry")
    sentinel = object()
    handler, events = object(), object()

    async def execute(*args, **kwargs):
        expected = {"on_model_chunk": handler, "event_queue": events}
        if entry == "execute_turn":
            expected.update(on_graph_input=None, projection_identity=None, **_no_native_continuation())
        assert kwargs == expected
        runtime.request_interrupt(session.id, "scope interrupt")
        await asyncio.sleep(0)
        assert control.get_interrupt_reason(session.id) == "scope interrupt"
        if outcome == "error":
            raise RuntimeError("controlled lifecycle fixture")
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return sentinel

    monkeypatch.setattr(runtime, "_" + entry, execute)
    arguments = [session, _request(session.id)]
    if entry == "resume_turn":
        arguments = [session, object(), "contract resume"]
    elif entry == "resume_after_approval":
        arguments = [session, {}]
    invocation = getattr(runtime, entry)(*arguments, on_model_chunk=handler, event_queue=events)
    if outcome == "success":
        assert await invocation is sentinel
    else:
        error = RuntimeError if outcome == "error" else asyncio.CancelledError
        with pytest.raises(error):
            await invocation
    assert control._execution_owners == {}
    assert control._interrupt_reasons == {}
    # A delayed stop after the invocation returned cannot retain historical
    # state or become a stop request for the next execution.
    runtime.request_interrupt(session.id, "delayed request")
    assert not control.is_interrupt_requested(session.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "error", "cancelled"])
async def test_prepared_execution_callbacks_keep_original_identity_and_release_control_scope(monkeypatch, outcome):
    """Wrapper contract only; no provider, checkpoint or recovery authority."""
    control = RuntimeControlRegistry()
    runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(), tool_runtime_service=object(),
        tool_registry=ToolRegistry(), runtime_control=control)
    session = _session("prepared-scope")
    request = _request(session.id)
    from src.schemas.framework_graph_input import FrameworkProjectionIdentity
    from tests.test_runtime_binding_persistence import make_binding

    identity = FrameworkProjectionIdentity(binding=make_binding(session.id, request.turn_id),
        assistant_message_id="original-assistant", snapshot_id="original-snapshot", snapshot_version=1,
        snapshot_created_at=datetime(2026, 10, 27))
    handler, events, sentinel = object(), object(), object()
    callbacks = []
    async def graph_input(asset):
        callbacks.append(("input", asset))
    async def execute(*args, **kwargs):
        assert kwargs == {"on_model_chunk": handler, "event_queue": events,
            "on_graph_input": graph_input, "projection_identity": identity, **_no_native_continuation()}
        runtime.request_interrupt(session.id, "active prepared invocation")
        await kwargs["on_graph_input"]({"original": True})
        return sentinel
    async def result_callback(result):
        assert result is sentinel and control.is_interrupt_requested(session.id)
        callbacks.append(("result", result))
        if outcome == "error":
            raise RuntimeError("controlled result callback failure")
        if outcome == "cancelled":
            raise asyncio.CancelledError
    monkeypatch.setattr(runtime, "_execute_turn", execute)
    invocation = runtime.execute_turn(session, request, on_model_chunk=handler, event_queue=events,
        on_graph_input=graph_input, projection_identity=identity, on_runtime_result=result_callback)
    if outcome == "success":
        assert await invocation is sentinel
    else:
        with pytest.raises(RuntimeError if outcome == "error" else asyncio.CancelledError):
            await invocation
    assert callbacks == [("input", {"original": True}), ("result", sentinel)]
    assert control._execution_owners == {} and control._interrupt_reasons == {}


def test_overlapping_control_owner_cannot_clear_running_execution():
    control = RuntimeControlRegistry()
    with control.execution_scope("session"):
        control.request_interrupt("session", "first owner's request")
        with pytest.raises(RuntimeError, match="active runtime execution"), control.execution_scope("session"):
            pass
        assert control.get_interrupt_reason("session") == "first owner's request"
    with control.execution_scope("session"):
        assert not control.is_interrupt_requested("session")
    assert control._execution_owners == {}
