"""Cooperative pause checkpoints for the pinned Deep Agents graph topology."""
from __future__ import annotations

import logging
from typing import Any

from src.schemas.framework_graph_input import FRAMEWORK_PAUSE_VERSION

try:
    from langchain.agents.middleware import AgentMiddleware
except ImportError:  # Loaded only when the optional framework pause path is selected.
    class AgentMiddleware:
        pass


FRAMEWORK_PAUSE_PROTOCOL = "enterprise_ai_qa_agent.framework_pause.v1"
FRAMEWORK_PAUSE_RESUME_TYPE = "framework_pause_resume"
logger = logging.getLogger(__name__)


class FrameworkPauseRecoveryRequired(RuntimeError):
    """The saved application pause contract cannot authorize native resume."""


class FrameworkPauseMiddleware(AgentMiddleware):
    """Pause only between committed LangGraph nodes, never by task cancellation."""

    name = "framework_pause"

    def __init__(self, *, turn_id: str, pause_probe):
        if not turn_id or not callable(pause_probe):
            raise ValueError("Framework pause middleware requires its turn and durable pause probe")
        super().__init__()
        self._turn_id = turn_id
        self._pause_probe = pause_probe

    async def _interrupt_if_requested(self, state: dict[str, Any], *, boundary: str) -> None:
        requested, reason = await self._pause_probe()
        if type(requested) is not bool or not isinstance(reason, str):
            raise RuntimeError("Framework pause probe returned an invalid durable request")
        if not requested:
            return
        logger.info("framework_pause_checkpoint_requested", extra={
            "turn_id": self._turn_id, "boundary": boundary, "protocol": FRAMEWORK_PAUSE_PROTOCOL,
        })
        from langgraph.types import interrupt

        interrupt({
            "protocol": FRAMEWORK_PAUSE_PROTOCOL,
            "schema_version": FRAMEWORK_PAUSE_VERSION,
            "turn_id": self._turn_id,
            "boundary": boundary,
            "reason": reason,
        })

    async def abefore_model(self, state, runtime):
        await self._interrupt_if_requested(state, boundary="before_model")
        return None

    async def aafter_model(self, state, runtime):
        await self._interrupt_if_requested(state, boundary="after_model")
        return None


async def never_pause() -> tuple[bool, str]:
    """Schema-only graph readers must retain topology without enabling control."""
    return False, ""


def approval_checkpoint_pause(snapshot, native_interrupts, *, turn_id: str, reason: str):
    """Hold an audited HITL checkpoint without inventing a graph interrupt.

    No upstream counterpart (checked: native_interrupts identity kernel,
    pinned LangGraph StateSnapshot/Command and LangChain per-call HITL): an
    application pause must not answer a pending human decision. Bind the whole
    pending batch and resume by reading it, preserving its native identities.
    """
    from src.application.deep_agents.result_projection import DeepAgentRuntimeError
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import FrameworkNativePause

    if not native_interrupts:
        raise DeepAgentRuntimeError("Approval checkpoint pause has no pending native approvals.")
    ordered = sorted(native_interrupts, key=lambda item: item.interrupt_id)
    first = ordered[0]
    stack, tasks = [snapshot], []
    while stack:
        current = stack.pop()
        for task in current.tasks:
            if task.id == first.graph_task_id:
                tasks.append(task)
            if task.state is not None and hasattr(task.state, "tasks"):
                stack.append(task.state)
    checkpoint_id = str(((snapshot.config or {}).get("configurable") or {}).get("checkpoint_id") or "")
    if len(tasks) != 1 or not checkpoint_id or not snapshot.next:
        raise DeepAgentRuntimeError("Approval checkpoint pause has no unique resumable native position.")
    return FrameworkNativePause.model_validate({
        "schema_version": 2, "protocol": FRAMEWORK_PAUSE_PROTOCOL, "turn_id": turn_id,
        "boundary": "waiting_approval", "reason": reason, "interrupt_id": first.interrupt_id,
        "checkpoint_id": checkpoint_id, "task_id": first.graph_task_id,
        "task_name": str(tasks[0].name), "task_path": list(tasks[0].path),
        "resume_value": {"type": "framework_approval_checkpoint_resume", "turn_id": turn_id,
            "interrupts_sha256": approval_value_hash([item.model_dump(mode="json") for item in ordered])},
    }).model_dump(mode="json")


def subagent_pause_position(binding, root, child):
    """Seal the native position only. A user resume still needs its owned command."""
    from src.application.deep_agents.native_pending import validate_native_subagent_position
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import FrameworkNativePause

    parent, _ = validate_native_subagent_position(binding, root, child)
    if len(child.snapshot.tasks) != 1 or len(parent.interrupts) != 1:
        raise FrameworkMessageStageRecoveryRequired("Framework subagent pause needs one isolated child task")
    task, = child.snapshot.tasks
    signal, = parent.interrupts
    value = signal.value
    if (not _is_framework_pause(value, binding.turn_id)
        or set(value) != {"protocol", "schema_version", "turn_id", "boundary", "reason"}
        or task.error is not None or task.name != "framework_pause." + value["boundary"]
        or child.snapshot.next != (task.name,)):
        raise FrameworkMessageStageRecoveryRequired("Framework subagent pause has no exact native model boundary")
    digest = approval_value_hash({"root": root.proof.model_dump(mode="json"),
        "child_checkpoint": child.checkpoint_sha256, "child_snapshot": child.snapshot_sha256,
        "child_writes": child.pending_writes_sha256})
    return FrameworkNativePause.model_validate({
        **value, "schema_version": 3, "interrupt_id": signal.id, "checkpoint_id": root.proof.checkpoint_id,
        "task_id": parent.id, "task_name": parent.name, "task_path": list(parent.path),
        "resume_value": {"type": FRAMEWORK_PAUSE_RESUME_TYPE, "turn_id": binding.turn_id},
        "subagent": {"checkpoint_namespace": child.checkpoint_namespace, "checkpoint_id": child.checkpoint_id,
            "subagent_type": child.subagent_type, "task_id": task.id, "task_name": task.name,
            "task_path": list(task.path), "originals_sha256": digest}})


async def _read_subagent_pause(graph, saver, config, *, events=None):
    from src.application.deep_agents.native_pending import (
        collect_native_pending, collect_native_subagent_pending, validate_native_subagent_callback_position,
    )

    binding = saver.runtime_source.binding
    root = await collect_native_pending(graph, saver, config)
    child = await collect_native_subagent_pending(graph, saver, config, root)
    if events is not None:
        validate_native_subagent_callback_position(binding, root, child, events[-2:])
    return subagent_pause_position(binding, root, child)


async def require_subagent_resume(graph, saver, config, snapshot, invoke_input, expected, binding):
    from langgraph.types import Command
    from src.application.deep_agents.result_projection import DeepAgentRuntimeError

    pending = any(task.name == "tools" and _is_framework_pause(item.value, binding.turn_id)
        for task in snapshot.tasks for item in task.interrupts)
    if not pending and expected is None:
        return
    if (not pending or graph is None or expected is None or expected.schema_version != 3
        or not isinstance(invoke_input, Command) or invoke_input.resume != {expected.interrupt_id: expected.resume_value}
        or await _read_subagent_pause(graph, saver, config) != expected):
        logger.warning("framework_subagent_pause_resume_rejected", extra={"binding_id": binding.binding_id})
        raise DeepAgentRuntimeError("Framework subagent pause differs from the current child or resume command.")


async def collect_native_pause_interrupt(agent, checkpointer, invoke_config, *, values, turn_id: str,
                                         subagent_graph=None, events=()):
    """Require a returned pause signal to match one durable native checkpoint task."""
    from src.application.deep_agents.result_projection import DeepAgentRuntimeError

    raw_interrupts = list(values.get("__interrupt__") or [])
    matching = [item for item in raw_interrupts if _is_framework_pause(getattr(item, "value", None), turn_id)]
    if not matching:
        return None
    if len(raw_interrupts) != 1 or len(matching) != 1 or checkpointer is None:
        raise DeepAgentRuntimeError("Framework pause does not identify one isolated checkpoint interrupt.")

    interrupt = matching[0]
    snapshot = await agent.aget_state(invoke_config, subgraphs=True)
    pending = []
    stack = [snapshot]
    while stack:
        current = stack.pop()
        for task in current.tasks:
            for item in task.interrupts:
                if _is_framework_pause(getattr(item, "value", None), turn_id):
                    pending.append((task, item))
            if task.state is not None and hasattr(task.state, "tasks"):
                stack.append(task.state)
    durable = [(task, item) for task, item in pending if item == interrupt]
    if len(pending) != 1 or len(durable) != 1:
        raise DeepAgentRuntimeError("Framework pause is not backed by one matching native checkpoint task.")
    task, item = durable[0]
    configurable = (snapshot.config or {}).get("configurable") or {}
    checkpoint_id = str(configurable.get("checkpoint_id") or "")
    if not checkpoint_id or not snapshot.next:
        raise DeepAgentRuntimeError("Framework pause checkpoint has no resumable native graph position.")
    if task.name == "tools":
        if subagent_graph is None:
            raise DeepAgentRuntimeError("Framework subagent pause requires its frozen child topology.")
        pause = await _read_subagent_pause(subagent_graph, checkpointer, invoke_config, events=events)
        if (pause.checkpoint_id != checkpoint_id or pause.task_id != task.id or pause.interrupt_id != item.id
            or pause.boundary != item.value["boundary"] or pause.reason != item.value["reason"]
            or snapshot.values.get("messages") != values.get("messages")):
            raise DeepAgentRuntimeError("Framework subagent pause changed during native inspection.")
        logger.info("framework_subagent_pause_captured", extra={"turn_id": turn_id,
            "checkpoint_id": checkpoint_id, "child_checkpoint_id": pause.subagent.checkpoint_id,
            "interrupt_id": pause.interrupt_id, "boundary": pause.boundary})
        return pause.model_dump(mode="json")
    value = dict(item.value)
    pause = {
        "schema_version": FRAMEWORK_PAUSE_VERSION,
        "protocol": FRAMEWORK_PAUSE_PROTOCOL,
        "turn_id": turn_id,
        "boundary": value["boundary"],
        "reason": value["reason"],
        "interrupt_id": str(item.id),
        "checkpoint_id": checkpoint_id,
        "task_id": str(task.id),
        "task_name": str(task.name),
        "task_path": list(task.path),
        "resume_value": {"type": FRAMEWORK_PAUSE_RESUME_TYPE, "turn_id": turn_id},
    }
    logger.info("framework_pause_checkpoint_captured", extra={
        "turn_id": turn_id, "boundary": pause["boundary"], "checkpoint_id": checkpoint_id,
        "interrupt_id": pause["interrupt_id"], "task_id": pause["task_id"], "task_name": pause["task_name"],
    })
    return pause


def _is_framework_pause(value, turn_id: str) -> bool:
    return (
        isinstance(value, dict)
        and value.get("protocol") == FRAMEWORK_PAUSE_PROTOCOL
        and type(value.get("schema_version")) is int
        and value.get("schema_version") == FRAMEWORK_PAUSE_VERSION
        and value.get("turn_id") == turn_id
        and value.get("boundary") in {"before_model", "after_model"}
        and isinstance(value.get("reason"), str)
    )


def require_native_pause_original(cur, settings, source, preparation, pause, framework_messages):
    """Materialize the current original on the caller's transaction, read only.

    Same official schema/Delta saver as terminal-original reads. A native
    approval batch is inspected with the existing identity kernel; no Command,
    interrupt consumption or alternate state reducer is introduced here.
    """
    from src.application.deep_agents.framework_transcript import serialize_messages
    from src.application.deep_agents.native_interrupts import collect_pending_tool_interrupts_from_snapshot
    from src.application.runtime.framework_native_schema import native_source_graph
    from src.application.deep_agents.native_pending import (
        read_native_pending_head, collect_native_subagent_pending_in_transaction,
    )
    from src.runtime.framework_approval_journal import FrameworkApprovalJournal
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    binding = source.binding
    config = {"configurable": {"thread_id": binding.thread_id}}
    with native_source_graph(cur, settings, source, preparation) as (graph, reader):
        if pause.schema_version == 3:
            root = read_native_pending_head(graph, reader, config)
            snapshot = root.snapshot
        else:
            snapshot = graph.get_state(config, subgraphs=True)
    if (snapshot.config is None or snapshot.config["configurable"].get("checkpoint_id") != pause.checkpoint_id
        or not snapshot.next or serialize_messages(snapshot.values.get("messages")) != framework_messages):
        raise FrameworkMessageStageRecoveryRequired("Paused result differs from its original native checkpoint or messages")
    if pause.schema_version == 3:
        child = collect_native_subagent_pending_in_transaction(cur, settings, source, root.proof, preparation)
        if (not pause.matches_subagent_topology(preparation, preparation.required_message_stage_version)
            or subagent_pause_position(binding, root, child) != pause):
            raise FrameworkMessageStageRecoveryRequired("Original subagent pause differs from the frozen child position")
        return []
    stack, native_tasks = [snapshot], []
    while stack:
        for task in stack.pop().tasks:
            native_tasks.append(task)
            if task.error is not None:
                raise FrameworkMessageStageRecoveryRequired("Paused native task has an unresolved error")
            if task.state is not None and hasattr(task.state, "tasks"):
                stack.append(task.state)
    if pause.schema_version == 2:
        journal = FrameworkApprovalJournal(settings)
        pending = collect_pending_tool_interrupts_from_snapshot(snapshot, read_task=lambda config, task_id:
            journal.pending_task_in_transaction(cur, binding, reader._storage_config(config), task_id))
        observed = approval_checkpoint_pause(snapshot, pending, turn_id=binding.turn_id, reason=pause.reason)
        if observed != pause.model_dump(mode="json"):
            raise FrameworkMessageStageRecoveryRequired("Paused result differs from its original native approval batch")
        return pending
    matches = [(task, item) for task in native_tasks for item in task.interrupts
        if _is_framework_pause(item.value, binding.turn_id)]
    if len(matches) != 1:
        raise FrameworkMessageStageRecoveryRequired("Paused result has no unique original native pause")
    task, item = matches[0]
    if (task.id != pause.task_id or task.name != pause.task_name or list(task.path) != pause.task_path
        or item.id != pause.interrupt_id or item.value.get("boundary") != pause.boundary
        or item.value.get("reason") != pause.reason):
        raise FrameworkMessageStageRecoveryRequired("Paused result differs from its original native pause task")
    return []
