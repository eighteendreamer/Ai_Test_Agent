"""One invocation/native-audit boundary for the two framework graph builders.

Extracted from DeepAgentRuntimeAdapter: this owns no admission, retry,
reconciliation or application finalization. Outcomes are read material only.
"""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any

from src.application.deep_agents.native_terminal import NativeTerminalRead
from src.application.deep_agents.result_projection import DeepAgentRuntimeError
from src.schemas.framework_approval import NativeToolInterrupt


logger = logging.getLogger(__name__)


async def _require_no_native_task_errors(snapshot, owner, model_call_policy):
    """An ordinary invocation cannot resolve a persisted failed task.

    No upstream counterpart (checked: native_interrupts._pending_tool_identity,
    pinned LangGraph 1.2.12 StateSnapshot/loop, v4 §8.2/§10): tool-interrupt
    rejection alone misses failed model/summary nodes before graph execution.
    Read-only recovery keeps its separate original evidence requirements.
    """
    from langgraph.types import StateSnapshot

    pending = [snapshot]
    while pending:
        for task in pending.pop().tasks:
            if task.error is not None:
                if model_call_policy is not None:
                    await model_call_policy.require_native_task_reconciliation(owner)
                logger.warning("framework_graph_execution_requires_reconciliation", extra={
                    "binding_id": owner.binding.binding_id, "task_id": owner.task_id,
                    "attempt_id": owner.attempt_id, "recovery_reason": "native_task_error"})
                raise DeepAgentRuntimeError("Graph retry requires reconciliation: native task has an unresolved error.")
            if isinstance(task.state, StateSnapshot):
                pending.append(task.state)


@dataclass(frozen=True)
class FrameworkGraphOutcome:
    values: dict[str, Any]
    subagent_events: list[dict[str, Any]]
    native_interrupts: list[NativeToolInterrupt]
    native_terminal: NativeTerminalRead | None
    native_pause: dict[str, Any] | None
    root_model_budget: dict[str, Any] | None


async def invoke_and_audit_framework_graph(*, agent, invoke_input, invoke_config,
        checkpointer, execution_owner, model_call_policy, execution_deadline,
        invoke_with_events=None, approval_checkpoint_pause_enabled=False,
        pause_probe=None, resume_approval_checkpoint=None,
        subagent_pause_graph=None, resume_subagent_pause=None) -> FrameworkGraphOutcome:
    """Keep original sync durability, cancellation and strict native checks.

    ``invoke_with_events`` is the existing Deep Agents event transport, not a
    replacement scheduler. The default directly invokes the supplied graph.
    Preserve the old boundary exception type for existing installed callers.
    """
    if checkpointer is not None and execution_owner is not None:
        snapshot = await agent.aget_state(invoke_config, subgraphs=True)
        await _require_no_native_task_errors(snapshot, execution_owner, model_call_policy)
        from src.application.deep_agents.native_pause import require_subagent_resume

        await require_subagent_resume(subagent_pause_graph, checkpointer, invoke_config,
            snapshot, invoke_input, resume_subagent_pause, execution_owner.binding)
    persistence_options = {"durability": "sync"} if checkpointer is not None else {}
    turn_id = str((invoke_config.get("configurable") or {}).get("thread_id") or "")
    audited_pending = None
    if resume_approval_checkpoint is not None:
        from src.application.deep_agents.native_interrupts import collect_pending_tool_interrupts
        from src.application.deep_agents.native_pause import approval_checkpoint_pause

        if not approval_checkpoint_pause_enabled or checkpointer is None or execution_owner is None or invoke_input is not None:
            raise DeepAgentRuntimeError("Approval checkpoint resume has no compatible read-only invocation.")
        pending = await collect_pending_tool_interrupts(agent, checkpointer, invoke_config)
        audited_pending = pending
        observed = approval_checkpoint_pause(snapshot, pending, turn_id=turn_id,
            reason=resume_approval_checkpoint["reason"])
        if observed != resume_approval_checkpoint:
            raise DeepAgentRuntimeError("Approval checkpoint changed before read-only resume.")
        ids = {item.interrupt_id for item in pending}
        values = {**snapshot.values, "__interrupt__": [item for item in snapshot.interrupts if item.id in ids]}
        events = []
        logger.info("framework_approval_checkpoint_resumed_read_only", extra={
            "binding_id": execution_owner.binding.binding_id, "checkpoint_id": observed["checkpoint_id"],
            "approval_count": len(pending)})
    elif invoke_with_events is not None:
        values, events = await invoke_with_events(persistence_options)
    else:
        values = await agent.ainvoke(invoke_input, config=invoke_config, **persistence_options)
        events = []
    # A committed completion/approval wait survives a later clock tick. A
    # graph that swallowed cancellation cannot disarm an already expired timer.
    if execution_deadline is not None and not execution_deadline.expired():
        execution_deadline.reschedule(None)
    from src.application.deep_agents.native_pause import collect_native_pause_interrupt

    native_pause = await collect_native_pause_interrupt(agent, checkpointer, invoke_config,
        values=values, turn_id=turn_id, subagent_graph=subagent_pause_graph, events=events)
    native_interrupts, terminal = [], None
    if native_pause is None and execution_owner is not None:
        from src.application.deep_agents.native_interrupts import collect_pending_tool_interrupts

        native_interrupts = (audited_pending if audited_pending is not None else
            await collect_pending_tool_interrupts(agent, checkpointer, invoke_config))
        reported_ids = {item.id for item in values.get("__interrupt__", [])}
        if {item.interrupt_id for item in native_interrupts} != reported_ids:
            raise DeepAgentRuntimeError("Returned interrupts disagree with pending native tasks.")
        if not native_interrupts:
            from src.application.deep_agents.native_terminal import collect_native_terminal

            terminal = await collect_native_terminal(agent, checkpointer, invoke_config, returned_values=values)
        elif approval_checkpoint_pause_enabled and pause_probe is not None and resume_approval_checkpoint is None:
            requested, reason = await pause_probe()
            if type(requested) is not bool or not isinstance(reason, str):
                raise DeepAgentRuntimeError("Approval checkpoint pause probe returned an invalid durable request.")
            if requested:
                from src.application.deep_agents.native_pause import approval_checkpoint_pause

                snapshot = await agent.aget_state(invoke_config, subgraphs=True)
                native_pause = approval_checkpoint_pause(snapshot, native_interrupts, turn_id=turn_id, reason=reason)
                logger.info("framework_approval_checkpoint_pause_captured", extra={
                    "binding_id": execution_owner.binding.binding_id, "checkpoint_id": native_pause["checkpoint_id"],
                    "approval_count": len(native_interrupts)})
    root_model_budget = (await model_call_policy.capture_root_budget(execution_owner.binding)
        if model_call_policy is not None else None)
    return FrameworkGraphOutcome(values=values, subagent_events=events, native_interrupts=native_interrupts,
        native_terminal=terminal, native_pause=native_pause, root_model_budget=root_model_budget)
