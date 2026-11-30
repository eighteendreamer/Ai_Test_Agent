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


async def collect_native_pause_interrupt(agent, checkpointer, invoke_config, *, values, turn_id: str):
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
    durable = [(task, item) for task, item in pending
        if item.id == interrupt.id and item.value == interrupt.value]
    if len(pending) != 1 or len(durable) != 1:
        raise DeepAgentRuntimeError("Framework pause is not backed by one matching native checkpoint task.")
    task, item = durable[0]
    configurable = (snapshot.config or {}).get("configurable") or {}
    checkpoint_id = str(configurable.get("checkpoint_id") or "")
    if not checkpoint_id or not snapshot.next:
        raise DeepAgentRuntimeError("Framework pause checkpoint has no resumable native graph position.")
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
