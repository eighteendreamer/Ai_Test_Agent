from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

from src.application.security.output_safety_policy import OutputSafetyPolicy


_AUDIT_OUTPUT_POLICY = OutputSafetyPolicy()

from src.graph.state import AgentGraphState
from src.runtime.session_event_sink import SessionEventSink
from src.runtime.execution_context import current_graph_event_sink
from src.schemas.session import ExecutionEvent


GRAPH_EVENT_LOG_VERSION_KEY = "framework_event_log_version"


def prepare_graph_event_log(state):
    """Only a new Turn with acknowledged events may opt into completion material.

    Historical/no-sink prefixes remain legal normal paths; their later durable
    suffix cannot retroactively prove the entire original collection.
    """
    context = state["context_bundle"]
    context.pop(GRAPH_EVENT_LOG_VERSION_KEY, None)
    sink = current_graph_event_sink()
    if isinstance(sink, SessionEventSink) and sink.runtime_owner is not None:
        binding = sink.runtime_owner.binding
        if state.get("session_id") != binding.session_id or state.get("turn_id") != binding.turn_id:
            raise ValueError("Runtime graph collection differs from its event sink scope")
        context[GRAPH_EVENT_LOG_VERSION_KEY] = 1


def truncate_text(value: str, limit: int = 180) -> str:
    normalized = " ".join(value.split())
    if len(normalized) <= limit:
        return normalized
    return normalized[: limit - 3] + "..."


def summarize_messages(messages: list[dict[str, Any]], limit: int = 2) -> list[dict[str, str]]:
    return [
        {
            "role": str(item.get("role", "unknown")),
            "content_preview": truncate_text(str(item.get("content", "")), 160),
        }
        for item in messages[:limit]
    ]


def append_graph_event(
    state: AgentGraphState,
    event_type: str,
    phase: str,
    message: str,
    **payload: Any,
) -> None:
    event = _build_graph_event(state, event_type, phase, message, **payload)
    _enqueue_graph_event(event)


async def append_graph_event_durable(
    state: AgentGraphState,
    event_type: str,
    phase: str,
    message: str,
    **payload: Any,
) -> None:
    """Owner-bound producers wait for the existing event transaction, not enqueue.

    Legacy graphs retain their synchronous queue/final-flush contract. This
    acknowledgement is an event fact, never graph/application completion proof.
    """
    event = _build_graph_event(state, event_type, phase, message, **payload)
    await _persist_graph_event_durable(event)


def governed_tool_event_type(status: str) -> str:
    if status not in {"completed", "partial", "failed", "denied"}:
        raise ValueError("Governed tool event requires a settled original status")
    return {"completed": "tool.execution_completed", "denied": "tool.execution_denied"}.get(
        status, "tool.execution_failed")


def subagent_event_details(item, *, pilot_stage):
    """One lifecycle event envelope for normal execution and original-source reads."""
    event_type = str(item.get("type") or "")
    messages = {
        "started": "Deep Agents cognitive subagent started.",
        "completed": "Deep Agents cognitive subagent completed.",
        "paused": "Deep Agents cognitive subagent paused at an interrupt.",
        "failed": "Deep Agents cognitive subagent failed.",
    }
    if event_type not in messages:
        raise ValueError("Deep Agents emitted an unsupported subagent lifecycle event")
    return ("graph.subagent_" + event_type, "deepagents.subagent", messages[event_type], {
        "harness": "deepagents", "pilot_stage": pilot_stage, "subagent_event": dict(item),
        "subagent_name": str(item.get("name") or ""),
        "subagent_run_id": str(item.get("run_id") or ""),
        "parent_run_id": str(item.get("parent_run_id") or ""),
        "dispatch_owner": "deepagents", "persistent_worker": False})


def _governed_tool_event_details(event_type, tool_harness, *, tool_key, call_id, record=None, replayed=None):
    phase = f"{tool_harness}.tool_governance"
    if event_type == "tool.execution_requested":
        if record is not None or replayed is not None:
            raise ValueError("Governed tool request cannot carry a completion record")
        message = ("Controlled graph requested a governed business tool." if tool_harness == "langgraph"
            else "Deep Agents requested a governed business tool.")
        payload = {"tool_key": tool_key, "call_id": call_id, "harness": tool_harness}
    else:
        if record is None or type(replayed) is not bool:
            raise ValueError("Governed tool completion requires its original settled record")
        values = record.model_dump(mode="python") if hasattr(record, "model_dump") else dict(record)
        if (governed_tool_event_type(values.get("status")) != event_type
            or (values.get("tool_key"), values.get("call_id")) != (tool_key, call_id)):
            raise ValueError("Governed tool completion differs from its original record")
        message = values["summary"]
        payload = {"tool_key": values["tool_key"], "call_id": values["call_id"],
            "tool_job_id": values.get("job_id"), "approval_id": values.get("approval_id"),
            "status": values["status"], "replayed": replayed, "harness": tool_harness}
    return phase, message, payload


def governed_tool_event_payload(state, event_type, tool_harness, *, tool_key, call_id, record=None, replayed=None):
    """One event shape for normal governed calls and original-source reads."""
    phase, message, payload = _governed_tool_event_details(event_type, tool_harness,
        tool_key=tool_key, call_id=call_id, record=record, replayed=replayed)
    return _graph_event_payload(state, phase, message, **payload)


async def append_governed_tool_event_durable(state, event_type, tool_harness, *,
                                               tool_key, call_id, record=None, replayed=None):
    phase, message, payload = _governed_tool_event_details(event_type, tool_harness,
        tool_key=tool_key, call_id=call_id, record=record, replayed=replayed)
    await append_graph_event_durable(state, event_type, phase, message, **payload)


async def append_graph_event_intent_durable(state, event: ExecutionEvent):
    """Append a supplied intent using the same ordered owner-bound ACK port."""
    if (event.session_id != state.get("session_id") or event.payload.get("turn_id") != state.get("turn_id")
        or event.payload.get("trace_id") != state.get("trace_id", "")
        or event.payload.get("step") != len(state.get("event_log", [])) + 1):
        raise ValueError("Prepared graph event differs from its original scope or next step")
    _record_graph_event(state, event)
    await _persist_graph_event_durable(event)


async def _persist_graph_event_durable(event):
    sink = current_graph_event_sink()
    if isinstance(sink, SessionEventSink) and sink.runtime_owner is not None:
        await sink.persist(event)
    else:
        _enqueue_graph_event(event)


async def complete_graph_event_log(state, native_terminal, *, returned_event_offset=0):
    """Optional material on an owner-bound acknowledged sink, never recovery authority.

    Legacy/no-sink calls retain their existing result contract; they cannot
    claim a persisted complete collection using this port.
    """
    if state.get("context_bundle", {}).get(GRAPH_EVENT_LOG_VERSION_KEY) != 1:
        return
    sink = current_graph_event_sink()
    if isinstance(sink, SessionEventSink) and sink.runtime_owner is not None:
        binding = sink.runtime_owner.binding
        if state.get("session_id") != binding.session_id or state.get("turn_id") != binding.turn_id:
            raise ValueError("Runtime graph collection differs from its event sink scope")
        await sink.complete_runtime_events(state["event_log"], native_terminal,
            returned_event_offset=returned_event_offset)


def _graph_event_payload(state, phase, message, **payload):
    event_payload: dict[str, Any] = {
        "step": len(state.get("event_log", [])) + 1,
        "phase": phase,
        "message": message,
        "turn_id": state.get("turn_id", ""),
        "trace_id": state.get("trace_id", ""),
    }
    if event_payload["trace_id"]:
        event_payload["correlation_id"] = f"{event_payload['trace_id']}:{event_payload['step']}"
    event_payload.update(_AUDIT_OUTPUT_POLICY.sanitize_for_audit(payload))
    return event_payload


def build_graph_event_intent(state, event_type, phase, message, *, event_id, timestamp, **payload) -> ExecutionEvent:
    """Pure audit projection: identity/time are supplied, not allocated here."""
    return ExecutionEvent(id=event_id, type=event_type, session_id=state.get("session_id", ""),
        timestamp=timestamp, payload=_graph_event_payload(state, phase, message, **payload))


def _build_graph_event(state, event_type, phase, message, **payload) -> ExecutionEvent:
    event = ExecutionEvent(type=event_type, session_id=state.get("session_id", ""),
        timestamp=datetime.now(timezone.utc), payload=_graph_event_payload(state, phase, message, **payload))
    _record_graph_event(state, event)
    return event


def _record_graph_event(state, event):
    state.setdefault("event_log", []).append({"id": event.id, "timestamp": event.timestamp.isoformat(),
        "type": event.type, "payload": event.payload})


def _enqueue_graph_event(event: ExecutionEvent) -> None:
    # The bounded sink persists a live prefix; finalization appends any
    # overflow suffix with the same IDs before the turn is settled.
    event_queue = current_graph_event_sink()
    if event_queue is not None:
        try:
            event_queue.put_nowait(event)
        except asyncio.QueueFull:
            if isinstance(event_queue, SessionEventSink) and event_queue.deferred_to_final_flush:
                return
            logging.getLogger(__name__).error("runtime_event_buffer_full", extra={
                "session_id": event.session_id, "event_id": event.id,
            })
            raise RuntimeError("Runtime event persistence buffer is full")
