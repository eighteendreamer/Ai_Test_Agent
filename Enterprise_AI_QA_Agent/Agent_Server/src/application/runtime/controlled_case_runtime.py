"""Formal input/governed execution and an explicit sole Session finalizer port."""
from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass
import logging
from typing import Any

from pydantic import TypeAdapter

from src.application.deep_agents.framework_transcript import serialize_messages
from src.application.models.framework_model_call_policy import model_config_fingerprint
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphRequest
from src.application.runtime.framework_graph_invocation import FrameworkGraphOutcome
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.application.test_runs.controlled_case_preparation import prepare_controlled_case_input
from src.runtime.execution_context import current_framework_owner, framework_owner_scope, graph_event_scope
from src.runtime.execution_logging import (
    append_graph_event_durable, append_graph_event_intent_durable, prepare_graph_event_log,
    complete_graph_event_log,
)
from src.schemas.controlled_case_task_input import (
    ControlledCasePreparedTaskInputAsset, controlled_case_native_input, controlled_case_schema_tools,
    ControlledCaseResultPreparation, ControlledCaseResultTaskInputAsset, ControlledCaseFinalizationTaskInputAsset,
    parse_controlled_case_task_input,
)
from src.application.runtime.turn_projection import RuntimeTurnResult
from src.schemas.framework_graph_input import FrameworkProjectionIdentity, FrameworkRuntimePreparation
from src.schemas.framework_transcript import CONTROLLED_CASE_CONTEXT_VERSION_KEY
from src.schemas.session import ExecutionEvent, ConversationResponse
from src.schemas.framework_runtime_result import ControlledCaseRuntimeResultAsset
from src.schemas.controlled_case_assessment import ControlledCaseAssessmentAsset
from src.schemas.controlled_case_settlement import ControlledCaseSettlementReceipt
from src.schemas.controlled_case_approval_wait import ControlledCaseApprovalWaitReceipt
from src.schemas.controlled_case_approval_repark import ControlledCaseApprovalReparkReceipt
from src.schemas.framework_tool_projection import FrameworkRuntimeToolProjection


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ControlledCaseRuntimeOutcome:
    """Original preparations; only an explicit atomic receipt proves settlement."""
    graph_outcome: FrameworkGraphOutcome
    state: dict[str, Any]
    tool_records: list[dict[str, Any]]
    runtime_result: RuntimeTurnResult | None = None
    result_asset: ControlledCaseRuntimeResultAsset | None = None
    conversation_response: ConversationResponse | None = None
    assessment_asset: ControlledCaseAssessmentAsset | None = None
    settlement_receipt: ControlledCaseSettlementReceipt | None = None
    approval_wait_receipt: ControlledCaseApprovalWaitReceipt | None = None
    approval_tool_projection: FrameworkRuntimeToolProjection | None = None
    approval_repark_receipt: ControlledCaseApprovalReparkReceipt | None = None


class ControlledCaseRuntime:
    """Reuse shared assembly/tools and the original one-shot executor.

    No upstream counterpart (checked: TurnContextAssembly, original case
    Session execution, controlled executor, v4 §9.2/§12.1): formal input has
    no business user row/message-stage. Do not fake one or run a second loop.
    Explicit Worker composition does not enable writers or grant recovery authority.
    """

    def __init__(self, *, runtime_service, session_service=None, assessment_service=None, settlement_service=None,
                 executor=None, approval_wait_service=None, approval_repark_service=None):
        if assessment_service is not None and session_service is None:
            raise ValueError("Controlled assessment requires explicit Session finalization assembly")
        if settlement_service is not None and assessment_service is None:
            raise ValueError("Controlled settlement requires explicit original assessment assembly")
        self._runtime = runtime_service
        self._sessions = session_service
        self._assessments = assessment_service
        self._settlements = settlement_service
        self._executor = executor
        self._approval_waits = approval_wait_service
        self._approval_reparks = approval_repark_service

    def require_dispatch_ready(self, task, *, capabilities):
        """Check complete producer composition before taking either owner."""
        if any(port is None for port in (self._sessions, self._assessments, self._settlements, self._executor)):
            raise ValueError("Controlled dispatch requires executor, finalizer, assessment and settlement")
        if task.operation == "case_approval":
            self._require_approval_dispatch_ready(task, capabilities)
            return
        if self._approval_waits is not None and capabilities.controlled_case_approval_wait_max_version < 1:
            from src.runtime.task_deferred import TaskDeferred

            raise TaskDeferred("framework_case_approval_wait_format_unavailable")
        if self._approval_waits is not None and capabilities.controlled_case_approval_state_available:
            from src.runtime.task_deferred import TaskDeferred

            if capabilities.controlled_case_checkpoint_max_version < 7:
                raise TaskDeferred("framework_case_checkpoint_format_unavailable")
            if capabilities.controlled_case_approval_wait_max_version < 2:
                raise TaskDeferred("framework_case_approval_wait_format_unavailable")
        self._executor.require_execution_available()
        if set(task.input) != {"case_execution_input"}:
            raise ValueError("Controlled dispatch requires its single frozen formal input")
        original = capabilities.require_case_input_format(task.input["case_execution_input"])
        if not isinstance(original, ControlledCaseFinalizationTaskInputAsset):
            raise ValueError("Controlled dispatch requires its frozen finalization preparation")
        state = original.runtime_preparation.initial_state
        if state["model_visible_tool_keys"] and (not self._runtime._deep_agent_governed_tools_enabled
                or self._runtime._tool_governance_service is None):
            raise ValueError("Controlled dispatch requires original business tool governance")

    def _require_approval_dispatch_ready(self, task, capabilities):
        """Complete producer composition only; dedicated claim still reads originals."""
        from src.runtime.task_deferred import TaskDeferred

        continuation = self._executor._approval_continuations
        if continuation is None or self._approval_reparks is None:
            raise ValueError("Controlled approval dispatch requires its continuation and return parking ports")
        configured = self._executor._framework_capabilities
        if configured is not None and configured != capabilities:
            raise ValueError("Controlled approval dispatch requires the same admitted Worker capabilities")
        if not (continuation._tasks is self._approval_reparks._tasks is self._settlements._tasks):
            raise ValueError("Controlled approval dispatch requires the same original Task store")
        for name in ('claim', 'delivery', 'successor', 'result', 'finalization', 'assessment', 'settlement'):
            if not getattr(capabilities, 'controlled_case_approval_' + name + '_available'):
                raise TaskDeferred('framework_case_approval_' + name + '_unavailable')
        if capabilities.controlled_case_checkpoint_max_version < 13:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")
        self._approval_reparks.require_return_parking_available(capabilities)
        self._executor.require_execution_available()
        if set(task.input) != {'controlled_case_approval_admission'}:
            raise ValueError("Controlled approval dispatch requires its single original admission")
        capabilities.require_case_approval_admission_format(task.input['controlled_case_approval_admission'])
        if not self._runtime._deep_agent_governed_tools_enabled or self._runtime._tool_governance_service is None:
            raise ValueError("Controlled approval dispatch requires original business tool governance")

    async def claim_approval_delivery(self, delivery, *, worker_id, capabilities):
        """Delegate unchanged dual-owner admission; never fabricate a first task."""
        return await self._executor._approval_continuations.claim(delivery,
            worker_id=worker_id, capabilities=capabilities)

    async def observe_expired_approval_delivery(self, delivery, *, capabilities):
        """Observe the original producer only; no execution or settlement grant."""
        from src.runtime.task_deferred import TaskDeferred

        if self._executor is None or self._executor._approval_continuations is None:
            raise TaskDeferred("framework_case_approval_expiry_port_unavailable")
        return await self._executor._approval_continuations.observe_expired(delivery, capabilities=capabilities)

    async def acknowledge_delivery(self, delivery, *, capabilities, controlled_case_reader=None):
        # Read-only receipt admission is deliberately independent of executor
        # availability and the current writer switch.
        command = capabilities.require_command_format(delivery)
        if command.operation == 'case_approval':
            if self._approval_reparks is None:
                raise ValueError("Controlled approval delivery requires its original return parking reader")
            stored = await self._approval_reparks._tasks.get(command.task_id, framework_capabilities=capabilities)
            if stored.result_status == 'waiting_approval':
                return await self._approval_reparks.acknowledge_delivery(delivery, capabilities=capabilities)
            if self._settlements is None:
                raise ValueError("Controlled approval delivery requires its original settlement reader")
            if controlled_case_reader is None:
                from src.runtime.controlled_case_result_reader import ControlledCaseResultReader

                controlled_case_reader = ControlledCaseResultReader(self._approval_reparks._tasks,
                    approval_continuations=self._approval_reparks._continuations, capabilities=capabilities)
            return await self._settlements.acknowledge_delivery(delivery, capabilities=capabilities,
                controlled_case_reader=controlled_case_reader)
        if self._settlements is None:
            raise ValueError("Controlled delivery requires its original settlement reader")
        stored = await self._settlements._tasks.get(command.task_id, framework_capabilities=capabilities)
        if stored.result_status == "waiting_approval":
            # This read is routing only. The dedicated reader rechecks the
            # full durable command/receipt scope in its own locked transaction.
            if self._approval_waits is None:
                raise ValueError("Controlled delivery requires its original approval wait reader")
            return await self._approval_waits.acknowledge_delivery(delivery, capabilities=capabilities)
        source_options = {"controlled_case_reader": controlled_case_reader} if controlled_case_reader is not None else {}
        return await self._settlements.acknowledge_delivery(delivery, capabilities=capabilities, **source_options)

    async def prepare_input(self, session, request, *, detail, item, version, attempt_id, projection_identity):
        # Capture all mutable inputs before retrieval/configuration awaits.
        session, request, detail, item, version = deepcopy((session, request, detail, item, version))
        scope = {"session_id": session.id, "turn_id": request.turn_id,
            "run_id": detail.run.id, "run_item_id": item.id, "execution_id": attempt_id}
        phase = "formal_input"
        try:
            identity = FrameworkProjectionIdentity.model_validate(projection_identity.model_dump(mode="json"))
            binding = request.runtime_binding
            metadata = session.metadata or {}
            if (current_framework_owner() is not None or binding is None or binding.runtime_kind != "langgraph"
                or binding.runtime_version != "v2.0.0" or identity.binding != binding
                or (request.session_id, request.turn_id) != (session.id, binding.turn_id)
                or binding.session_id != session.id or session.project_id != detail.run.project_id
                or request.user_message_id is not None or session.messages or session.snapshot_count != 0
                or identity.snapshot_version != 1
                or session.mode_key != detail.run.mode_key or request.mode_key != detail.run.mode_key
                or metadata.get("source") != "test_run_agent_execution"
                or metadata.get("run_id") != detail.run.id or metadata.get("run_item_id") != item.id):
                raise ValueError("Controlled preparation requires its dedicated original formal Session and binding")
            context = build_agent_case_context(detail, item, version)
            if request.user_message != context.objective:
                raise ValueError("Controlled preparation input differs from its formal objective")
            native = controlled_case_native_input(context, attempt_id, binding.turn_id)
            # Validate the original claim/plan/attempt BEFORE retrieval. This
            # pure seed is not persisted or used as application preparation.
            seed = ControlledCaseGraphRequest(session_id=session.id, turn_id=binding.turn_id,
                trace_id=request.trace_id, model_key=request.model_key, checkpoint_namespace=binding.checkpoint_namespace,
                system_prompt="", framework_messages=native)
            prepare_controlled_case_input(detail=detail, item=item, version=version,
                attempt_id=attempt_id, binding=binding, graph_request=seed)
            phase = "model_configuration"
            config = self._runtime._model_runtime_service.get_model_config(request.model_key)
            if (config is None or model_config_fingerprint(config) != binding.model_config_fingerprint
                or (config.provider, config.transport) != (binding.model_provider, binding.model_transport)):
                raise ValueError("Controlled preparation differs from its bound model configuration")
            phase = "context_assembly"
            if self._runtime._turn_context_assembly is None:
                raise RuntimeError("Controlled context assembly is unavailable in this Worker")
            # Preparation owns reserved framework flags. Request context cannot
            # turn formal data into Deep Agents state or transcript authority.
            request.context = {key: value for key, value in request.context.items()
                if not key.startswith(("framework_", "deep_agent_")) and key != CONTROLLED_CASE_CONTEXT_VERSION_KEY}
            request.context.update(context.runtime_context(), attempt_id=attempt_id,
                case_execution_managed=True, case_assessment_requested=True,
                trusted_security_runtime_direct_execution=False)
            if request.mode_key == "ui_automation":
                # Same managed RunItem rule as SessionService.execute_case_turn.
                request.skill_keys = [key for key in request.skill_keys if key != "playwright-e2e-testing"]
            state = self._runtime._build_initial_state(session, request, include_framework_transcript=False)
            state["runtime_messages"] = [{"role": "user", "content": context.objective}]
            state["framework_messages"] = native
            state["context_bundle"].update({CONTROLLED_CASE_CONTEXT_VERSION_KEY: 1,
                "framework_tool_projection_version": 3,
                "framework_model_protocol": {"provider": config.provider, "transport": config.transport}})
            # These observed event intents live in the same frozen input. The
            # running owner acknowledges their original IDs before graph work.
            # Never leak them into another Turn's active sink during preparation.
            with graph_event_scope(None):
                state = await self._runtime._turn_context_assembly.prepare(state)
            from src.application.testing.verification_service import VerificationService
            from src.schemas.framework_verification_projection import parse_verification_preparation, VERIFICATION_PREPARATION_KEY

            verification = VerificationService.prepare_projection(identity, trace_id=state["trace_id"],
                mode_key=state["mode_key"])
            state["context_bundle"][VERIFICATION_PREPARATION_KEY] = verification
            if (state["selected_model_provider"], state["selected_model_transport"]) != (
                    binding.model_provider, binding.model_transport):
                raise ValueError("Controlled context assembly cannot replace the bound model protocol")
            graph = ControlledCaseGraphRequest(session_id=session.id, turn_id=binding.turn_id,
                trace_id=state["trace_id"], model_key=state["selected_model_key"],
                checkpoint_namespace=binding.checkpoint_namespace, system_prompt=state["system_prompt"],
                framework_messages=state["framework_messages"], business_tools=controlled_case_schema_tools(state),
                interrupt_on={key: {"allowed_decisions": ["approve", "reject"]}
                    for key in state["approval_required_tool_keys"]})
            phase = "frozen_preparation"
            asset = prepare_controlled_case_input(detail=detail, item=item, version=version,
                attempt_id=attempt_id, binding=binding, graph_request=graph,
                runtime_preparation=FrameworkRuntimePreparation(identity=identity, initial_state=state),
                result_preparation=ControlledCaseResultPreparation(schema_version=1,
                    timestamp_source="native_checkpoint.ts", output_contract="current_final_ai_text"),
                verification_preparation=parse_verification_preparation(verification))
        except (Exception, asyncio.CancelledError) as exc:
            logger.warning("controlled_case_runtime_preparation_failed", extra={**scope,
                "recovery_reason": phase, "error_type": type(exc).__name__})
            raise
        logger.info("controlled_case_runtime_input_prepared", extra={**scope, "binding_id": binding.binding_id,
            "artifact_id": asset.asset_sha256, "visible_tool_count": len(state["model_visible_tool_keys"])})
        return asset

    async def execute(self, task, *, executor=None, resource_id, fencing_token, capabilities=None):
        task = task.model_copy(deep=True)
        executor = executor if executor is not None else self._executor
        if executor is None:
            raise ValueError("Controlled runtime requires its explicit original executor")
        # Read the dedicated successor's original state before begin; never
        # fake a first-input Task or upgrade a historical wait without slots.
        approval = task.operation == "case_approval"
        wait_asset = None
        continuation = getattr(executor, "_approval_continuations", None) if approval else None
        # Carry the same delivery snapshot through preparation, graph and
        # post-drain parking/settlement. Never re-read defaults after awaiting.
        capabilities = capabilities if capabilities is not None else getattr(executor, "_framework_capabilities", None)
        try:
            if approval:
                if continuation is None:
                    raise ValueError("Controlled approval runtime requires its dedicated continuation port")
                if capabilities.controlled_case_approval_generation_available:
                    if self._approval_reparks is None:
                        from src.runtime.task_deferred import TaskDeferred

                        raise TaskDeferred("framework_case_approval_generation_port_unavailable")
                    self._approval_reparks.require_return_parking_available(capabilities)
                elif self._approval_reparks is not None and capabilities.controlled_case_approval_repark_available:
                    self._approval_reparks.require_return_parking_available(capabilities)
                original, wait_asset = await continuation.prepare_runtime(task, capabilities=capabilities)
            else:
                original = parse_controlled_case_task_input(task.input.get("case_execution_input"))
            if not isinstance(original, ControlledCasePreparedTaskInputAsset):
                raise ValueError("Controlled runtime requires its frozen full application preparation")
        except (TypeError, ValueError) as exc:
            logger.warning("controlled_case_runtime_execution_rejected", extra={"task_id": task.id,
                "session_id": task.session_id, "turn_id": task.turn_id,
                "recovery_reason": "frozen_preparation_unavailable", "error_type": type(exc).__name__})
            raise
        state = None
        records = []
        runtime_result = None
        result_asset = None
        conversation_response = None
        assessment_asset = None
        approval_tool_projection = None
        generation_required = False
        original_materials = list(wait_asset.tool_materials) if wait_asset is not None else []
        settlement_owner = deepcopy(task.runtime_owner)

        async def build(prepared):
            nonlocal state
            if not isinstance(prepared, ControlledCasePreparedTaskInputAsset) or prepared.asset_sha256 != original.asset_sha256:
                raise ValueError("Controlled runtime preparation changed before execution")
            if wait_asset is not None:
                state = deepcopy(wait_asset.state)
                records[:] = deepcopy(state["tool_results"])
                state.update(pending_turn={}, termination_reason="", control_state="resuming", continue_loop=True)
                prepare_graph_event_log(state)
                await append_graph_event_durable(state, "turn.resumed", "langgraph.hitl",
                    "Owned formal approval continuation started from its original application state.",
                    approval_id=task.reference_id, decision_id=task.input["controlled_case_approval_admission"]["decision_id"])
            else:
                state = deepcopy(prepared.runtime_preparation.initial_state)
                intents, state["event_log"] = state["event_log"], []
                for event in intents:
                    await append_graph_event_intent_durable(state, ExecutionEvent(session_id=state["session_id"], **event))
                prepare_graph_event_log(state)
                await append_graph_event_durable(state, "runtime.turn_started", "runtime",
                    "Controlled formal case execution started for the current turn.", harness="langgraph",
                    mode_key=state["mode_key"])
            if state["model_visible_tool_keys"] and (not self._runtime._deep_agent_governed_tools_enabled
                    or self._runtime._tool_governance_service is None):
                raise RuntimeError("Controlled assembled business tool governance is unavailable")
            tools, _ = await self._runtime._build_deep_agent_business_tools(state=state, tool_records=records,
                original_materials=original_materials)
            return tools

        async def project(prepared, outcome):
            nonlocal state, runtime_result, result_asset, conversation_response, assessment_asset, approval_tool_projection, generation_required
            if wait_asset is not None:
                from src.application.runtime.tool_messages import rejection_projector_from_original_slot
                from src.application.runtime.controlled_case_wait_projection import project_controlled_approval_progress
                from src.schemas.framework_approval import framework_approval_id, framework_tool_call_id

                native, = [n for n in wait_asset.natives if framework_approval_id(task.runtime_binding, n) == task.reference_id]
                projector = rejection_projector_from_original_slot(binding=task.runtime_binding, source=native,
                    approval_id=task.reference_id, call_id=framework_tool_call_id(task.runtime_binding, native),
                    tool_records=wait_asset.state["tool_results"], hygiene_metadata=wait_asset.hygiene_metadata,
                    include_runtime_message=True)
                await continuation.apply_decision(task, capabilities=capabilities, rejection_projector=projector)
                approval_tool_projection = await continuation.read_tool_projection(task, capabilities=capabilities)
                original_materials.append(approval_tool_projection)
                pending = {framework_approval_id(task.runtime_binding, n) for n in outcome.native_interrupts}
                if not pending.issubset({a["id"] for a in wait_asset.state["pending_approvals"]}):
                    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired

                    if (self._approval_reparks is None or not capabilities.controlled_case_approval_repark_available
                            or not capabilities.controlled_case_approval_generation_available):
                        logger.warning("controlled_case_approval_successor_parking_required", extra={"task_id": task.id,
                            "session_id": task.session_id, "approval_id": task.reference_id,
                            "native_interrupt_count": len(pending), "automatic_replay": False})
                        raise FrameworkApprovalRecoveryRequired("Controlled new native approval batch requires successor parking")
                    logger.info("controlled_case_approval_generation_returned", extra={"task_id": task.id,
                        "session_id": task.session_id, "approval_id": task.reference_id,
                        "native_interrupt_count": len(pending), "automatic_replay": False})
                    generation_required = True
                    await append_graph_event_durable(state, "runtime.case_approval_applied", "langgraph.hitl",
                        "Formal result applied; new native batch requires original generation retention and parking.",
                        approval_id=task.reference_id, tool_job_id=approval_tool_projection.record.job_id,
                        status=approval_tool_projection.record.status, material_sha256=approval_tool_projection.sha256)
                    return
                state = project_controlled_approval_progress(wait_asset, approval_tool_projection,
                    outcome.values.get("messages", []), outcome.native_interrupts, state["event_log"], state=state,
                    records=records, materials=original_materials, root_model_budget=outcome.root_model_budget)
                records[:] = deepcopy(state["tool_results"])
                await append_graph_event_durable(state, "runtime.case_approval_applied", "langgraph.hitl",
                    "Formal tool result applied; atomic re-park or finalization remains separate.",
                    approval_id=task.reference_id, tool_job_id=approval_tool_projection.record.job_id,
                    status=approval_tool_projection.record.status, material_sha256=approval_tool_projection.sha256)
                if outcome.native_terminal is not None and capabilities.controlled_case_approval_result_available:
                    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
                    from src.runtime.framework_runtime_results import FrameworkRuntimeResults

                    owner = current_framework_owner()
                    projected = await ControlledCaseResultReader(executor._tasks, approval_continuations=continuation,
                        capabilities=capabilities).prepare(owner, prepared, outcome, state['event_log'])
                    await append_graph_event_intent_durable(state, projected.events[-1])
                    await complete_graph_event_log(state, outcome.native_terminal.proof.model_dump(mode='json'))
                    result_asset = await FrameworkRuntimeResults(executor._tasks).freeze_controlled_case(owner,
                        runtime_result=projected, native=outcome.native_terminal,
                        approval_continuations=continuation, capabilities=capabilities)
                    runtime_result, state = projected, deepcopy(projected.state)
                    if self._sessions is not None and capabilities.controlled_case_approval_finalization_available:
                        result_reader = ControlledCaseResultReader(executor._tasks,
                            approval_continuations=continuation, capabilities=capabilities)
                        conversation_response = await self._sessions.finalize_controlled_case_result(owner,
                            native=outcome.native_terminal, controlled_case_reader=result_reader)
                        if self._assessments is not None and capabilities.controlled_case_approval_assessment_available:
                            assessment_asset = await self._assessments.freeze(owner,
                                native=outcome.native_terminal, controlled_case_reader=result_reader)
                # A pending outcome still needs its explicit re-park port.
                # Session application alone is not Assessment/settlement.
                return
            if not isinstance(prepared, ControlledCaseResultTaskInputAsset) or outcome.native_interrupts:
                # Historical preparation is not silently upgraded. Native wait
                # is parked only by the explicit post-drain composition below.
                return
            from src.runtime.controlled_case_result_reader import ControlledCaseResultReader

            owner = current_framework_owner()
            projected = await ControlledCaseResultReader(executor._tasks).prepare(
                owner, prepared, outcome, state["event_log"])
            await append_graph_event_intent_durable(state, projected.events[-1])
            await complete_graph_event_log(state, outcome.native_terminal.proof.model_dump(mode="json"))
            if isinstance(prepared, ControlledCaseFinalizationTaskInputAsset):
                from src.runtime.framework_runtime_results import FrameworkRuntimeResults

                result_asset = await FrameworkRuntimeResults(executor._tasks).freeze_controlled_case(
                    owner, runtime_result=projected, native=outcome.native_terminal)
                if self._sessions is not None:
                    conversation_response = await self._sessions.finalize_controlled_case_result(
                        owner, native=outcome.native_terminal)
                    if self._assessments is not None:
                        assessment_asset = await self._assessments.freeze(owner, native=outcome.native_terminal)
            runtime_result = projected
            state = deepcopy(projected.state)

        outcome = await executor.execute(task, build_business_tools=build,
            resource_id=resource_id, fencing_token=fencing_token, project_outcome=project, capabilities=capabilities)
        settlement_receipt = None
        approval_wait_receipt = None
        approval_repark_receipt = None
        if (approval and outcome.native_interrupts and self._approval_reparks is not None
                and capabilities.controlled_case_approval_repark_available):
            # Same post-drain boundary as initial parking and settlement. The
            # existing progress/repark kernels reload either exact siblings or
            # explicitly enabled generation originals, never an initial task.
            with framework_owner_scope(settlement_owner):
                options = {}
                if generation_required:
                    governance = self._runtime._tool_governance_service
                    if governance is None:
                        raise ValueError("Controlled generation requires original business tool governance")
                    context = self._runtime._deep_agent_governance_context(state)
                    options['proposals'] = [governance.prepare_framework_approval(settlement_owner.binding, n, context)
                        for n in outcome.native_interrupts]
                approval_repark_receipt = await self._approval_reparks.park_returned(task,
                    event_log=state["event_log"], capabilities=capabilities, **options)
                if generation_required:
                    retained = await self._approval_reparks._progress.read_for_task(task.id, capabilities=capabilities)
                    state, records = deepcopy((retained.state, retained.state['tool_results']))
            logger.info("controlled_case_runtime_approval_reparked", extra={"task_id": task.id,
                "attempt_id": task.attempt_id, "wait_sha256": approval_repark_receipt.receipt_sha256,
                "approval_count": len(approval_repark_receipt.batch), "automatic_replay": False})
        if not approval and self._approval_waits is not None and outcome.native_interrupts:
            if outcome.native_terminal is not None or outcome.subagent_events:
                raise ValueError("Controlled wait requires its original direct pending outcome")
            # Same post-drain boundary as settlement: no live sink can race
            # clearing the Session lease. Candidate preparation is pure; the
            # atomic port reloads the complete native and business originals.
            with framework_owner_scope(settlement_owner):
                governance = self._runtime._tool_governance_service
                if governance is None:
                    raise ValueError("Controlled wait requires original business tool governance")
                context = self._runtime._deep_agent_governance_context(state)
                proposals = [governance.prepare_framework_approval(settlement_owner.binding, item, context)
                    for item in outcome.native_interrupts]
                if capabilities is not None and capabilities.controlled_case_approval_state_available:
                    approval_wait_receipt = await self._approval_waits.park(settlement_owner, proposals=proposals,
                        event_log=state["event_log"], capabilities=capabilities,
                        hygiene_metadata=self._runtime._transcript_hygiene_service.tool_message_metadata())
                    asset = await self._approval_waits.read_state_for_task(task.id, capabilities=capabilities)
                    state = deepcopy(asset.state)
                    records = deepcopy(state["tool_results"])
                else:
                    approval_wait_receipt = await self._approval_waits.park(settlement_owner, proposals=proposals)
        if (self._settlements is not None and assessment_asset is not None
            and (not approval or capabilities.controlled_case_approval_settlement_available)):
            # The executor has drained/closed its original event sink. Do not
            # clear the Session lease inside project(), while that sink can
            # still be writing. Re-enter only the captured identity; the atomic
            # service rechecks actual authority, never this ContextVar alone.
            with framework_owner_scope(settlement_owner):
                source_options = {}
                if approval:
                    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader

                    source_options["controlled_case_reader"] = ControlledCaseResultReader(executor._tasks,
                        approval_continuations=continuation, capabilities=capabilities)
                settlement_receipt = await self._settlements.complete(settlement_owner,
                    native=outcome.native_terminal, **source_options)
        return ControlledCaseRuntimeOutcome(graph_outcome=outcome, state=state, tool_records=records,
            runtime_result=runtime_result, result_asset=result_asset, conversation_response=conversation_response,
            assessment_asset=assessment_asset, settlement_receipt=settlement_receipt,
            approval_wait_receipt=approval_wait_receipt, approval_tool_projection=approval_tool_projection,
            approval_repark_receipt=approval_repark_receipt)
