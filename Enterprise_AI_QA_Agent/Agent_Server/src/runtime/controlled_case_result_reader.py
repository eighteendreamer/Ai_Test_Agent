"""Owned formal original reads; no recovery admission, writes or finalizer."""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging

from src.application.deep_agents.native_terminal import require_native_terminal_original
from src.application.models.framework_model_budget_projection import read_model_budget_material
from src.application.runtime.controlled_case_projection import project_controlled_case_result
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_event_completion import _event_references, _require_ordered_log, read_completion
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.framework_tool_materials import (
    read_original_tool_inputs, read_unapproved_tool_materials, read_projected_job_outputs, with_verified_tool_objects,
)
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction
from src.runtime.postgres_tool_job_store import _job_from_row
from src.runtime.task_deferred import TaskDeferred
from src.schemas.controlled_case_task_input import ControlledCaseResultTaskInputAsset, parse_controlled_case_task_input
from src.schemas.runtime_binding import RuntimeCheckpointSource


logger = logging.getLogger(__name__)


def _require(condition, message):
    if not condition:
        raise FrameworkMessageStageRecoveryRequired(message)


class ControlledCaseResultReader:
    """Same sources/rules for live prepare and completed-collection reads.

    This still requires the original live dual owner. It cannot recover an
    expired task, freeze a result asset, finalize a Session or judge a case.
    Model settlement is checked; absent response objects are NOT invented or
    promoted to model-response import evidence.
    """

    def __init__(self, tasks, *, approval_continuations=None, capabilities=None):
        self._tasks = tasks
        self._approval_continuations, self._capabilities = approval_continuations, capabilities

    def require_approval_finalization_available(self):
        """Explicit projection port availability, not an execution admission."""
        caps = self._capabilities
        if caps is None or not caps.controlled_case_approval_finalization_available:
            raise TaskDeferred("framework_case_approval_finalization_unavailable")
        if caps.controlled_case_checkpoint_max_version < 11:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")

    def require_approval_assessment_available(self):
        """Availability of the original evaluator, not formal completion."""
        caps = self._capabilities
        if caps is None or not caps.controlled_case_approval_assessment_available:
            raise TaskDeferred("framework_case_approval_assessment_unavailable")
        if caps.controlled_case_checkpoint_max_version < 12:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")

    def require_approval_settlement_available(self):
        """Availability of the sole atomic writer, not an ACK/read gate."""
        caps = self._capabilities
        if caps is None or not caps.controlled_case_approval_settlement_available:
            raise TaskDeferred("framework_case_approval_settlement_unavailable")
        if caps.controlled_case_checkpoint_max_version < 13:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")

    def original_input_in_transaction(self, cur, owner, locked, task):
        """Resolve the real producer and frozen root; never fabricate a Task.

        Approval history remains immutable and uses the same historical source
        readers as claim. A terminal is not a new pending-batch admission.
        """
        if task['operation'] == 'case_execute':
            return parse_controlled_case_task_input(task['input_payload']['case_execution_input']), None, None, (), task
        continuation, caps = self._approval_continuations, self._capabilities
        # Retained result originals remain readable with creation disabled.
        # The writer switch still gates the pending7/8/14 -> result9 boundary;
        # it must not prevent a terminal delivery from proving its exact ACK.
        if caps is None or (not caps.controlled_case_approval_result_available
                and locked.attempt.checkpoint_version not in {9, 10, 11, 12, 13}):
            raise TaskDeferred("framework_case_approval_result_unavailable")
        if caps.controlled_case_checkpoint_max_version < 9:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")
        _require(task['operation'] == 'case_approval' and continuation is not None
            and continuation._tasks._settings == self._tasks._settings,
            "Controlled approval result requires its dedicated original reader")
        from src.runtime.controlled_case_approval_progress import ControlledCaseApprovalProgress
        from src.schemas.controlled_case_admission import read_approval_history_checkpoint, read_result_checkpoint
        from src.schemas.framework_approval import framework_approval_id

        saved = continuation._locked(cur, continuation._wire(cur, task['id'], caps), caps)
        _require(saved.task == task and saved.case.attempt.id == locked.attempt.id,
            "Controlled approval result changed its original physical producer")
        progress = ControlledCaseApprovalProgress(continuation)
        retained = read_result_checkpoint(locked.attempt) if locked.attempt.checkpoint_version in {9, 10, 11, 12, 13} else None
        if retained is None:
            current = continuation._submission.current_wait_in_transaction(cur, saved.origin_command, saved.case,
                saved.session, saved.owner, saved.wait, saved.origin, caps)
            parent = current.state_asset
        else:
            from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks

            # Application finalization consumes pending_turn. Read the same
            # historical state/decision/parking originals, not that mutable
            # current-admission marker. Every predecessor must have returned;
            # unlike current admission, no trailing live progress is allowed.
            initial, predecessors = progress._read_history(cur, saved, caps)
            if predecessors and not caps.controlled_case_approval_successor_available:
                raise TaskDeferred("framework_case_approval_successor_unavailable")
            reparks, parent = ControlledCaseApprovalReparks(continuation), initial.state_asset
            for predecessor, asset in predecessors:
                reparks._read_receipt(cur, predecessor, asset, caps)
                parent = asset
            logger.info("controlled_case_result_approval_history_read", extra={"task_id": task['id'],
                "binding_id": owner.binding.binding_id, "predecessor_count": len(predecessors), "automatic_replay": False})
        _require(parent is not None and len(parent.natives) == 1
            and framework_approval_id(owner.binding, parent.natives[0]) == task['reference_id'],
            "Controlled approval terminal requires its last original pending sibling")
        plan, selected = progress._selected(cur, saved)
        _require(retained is None or (retained.approval_admission == saved.admission
            and retained.decision_receipt == plan.receipt),
            "Controlled result changed its original approval lineage")
        lineage = dict(approval_history=(retained.approval_history if retained is not None
                else read_approval_history_checkpoint(locked.attempt)),
            approval_admission=saved.admission, decision_receipt=plan.receipt)
        applied = tuple(item for item in parent.tool_materials if item.record.approval_id is not None) + (selected,)
        original = caps.require_case_input_format(saved.origin['input_payload']['case_execution_input'])
        return original, lineage, parent, applied, saved.origin

    async def prepare(self, owner, original, outcome, event_log):
        if outcome.native_terminal is None or outcome.native_interrupts or outcome.subagent_events:
            raise ValueError("Controlled result preparation requires its completed direct native outcome")
        return await self._run(owner, original, outcome.native_terminal,
            event_log=event_log, root_model_budget=outcome.root_model_budget)

    async def read(self, owner, original, native):
        return await self._run(owner, original, native)

    async def _run(self, owner, original, native, *, event_log=None, root_model_budget=None):
        # Capture JSON/native values before yielding to the DB thread. Retain
        # the worker-only second lease, not a serialized/stripped owner.
        owner, original, native, event_log, root_model_budget = deepcopy((owner, original, native, event_log, root_model_budget))
        scope = {"task_id": getattr(owner, "task_id", None), "binding_id": getattr(getattr(owner, "binding", None), "binding_id", None)}
        try:
            result = await asyncio.to_thread(with_verified_tool_objects, self._tasks._settings,
                self._read, owner, original, native, event_log, root_model_budget)
        except (Exception, asyncio.CancelledError) as exc:
            logger.warning("controlled_case_result_read_rejected", extra={**scope, "error_type": type(exc).__name__,
                "recovery_reason": "original_materials_unsettled", "automatic_replay": False})
            raise
        logger.info("controlled_case_result_originals_read", extra={**scope,
            "checkpoint_id": native.proof.checkpoint_id, "event_collection_completed": event_log is None,
            "application_finalized": False})
        return result

    def _read(self, owner, original, native, event_log, root_model_budget, *, verified_tools):
        with postgres_connect(self._tasks._settings) as connection, connection.cursor() as cur:
            return self.read_in_transaction(cur, owner, original, native,
                event_log=event_log, root_model_budget=root_model_budget, verified_tools=verified_tools)

    def read_in_transaction(self, cur, owner, original, native, *, verified_tools, event_log=None, root_model_budget=None):
        """Same original checks for readers and the existing owner's asset write."""
        original = parse_controlled_case_task_input(original)
        _require(owner is not None and owner.controlled_case_lease is not None
            and isinstance(original, ControlledCaseResultTaskInputAsset) and owner.binding == original.graph_input.binding,
            "Controlled result requires its original selected preparation and dual owner")
        locked, task = self._lock_running_source(cur, owner)
        resolved = self.original_input_in_transaction(cur, owner, locked, task)
        return self.read_live_originals_in_transaction(cur, owner, original, native, locked, task, resolved,
            event_log=event_log, root_model_budget=root_model_budget, verified_tools=verified_tools)

    def _lock_running_source(self, cur, owner):
        tasks, settings = self._tasks, self._tasks._settings
        configure_runtime_owner_transaction(cur, settings)
        locked = assert_runtime_owner(cur, settings, owner)
        cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (owner.task_id,))
        task = cur.fetchone()
        _require(task is not None and task["status"] == "running" and task["lease_token"] == owner.owner_token,
            "Controlled result task is not running or its captured lease changed")
        # Live result/asset/projection reads need the explicit result port.
        # Historical settlement readers validate their own scoped originals
        # and bypass this live-owner entry, never the shared material checks.
        caps = self._capabilities
        if task["operation"] == "case_approval" and (caps is None or not caps.controlled_case_approval_result_available):
            raise TaskDeferred("framework_case_approval_result_unavailable")
        return locked, task

    def read_projection_source_in_transaction(self, cur, owner, native):
        """Resolve input/history once for this locked projection source read.

        No cross-transaction cache or caller-supplied validated material. The
        live fences and every original/result check remain the same as read().
        """
        _require(owner is not None and owner.controlled_case_lease is not None,
            "Controlled projection requires its original live dual owner")
        locked, task = self._lock_running_source(cur, owner)
        if task["operation"] == "case_approval":
            self.require_approval_finalization_available()
        resolved = self.original_input_in_transaction(cur, owner, locked, task)
        original = parse_controlled_case_task_input(resolved[0])
        _require(isinstance(original, ControlledCaseResultTaskInputAsset) and owner.binding == original.graph_input.binding,
            "Controlled projection differs from its original selected preparation")
        result, _ = self._read_resolved_originals_in_transaction(cur, owner, original, native, locked, task, resolved)
        assert_runtime_owner(cur, self._tasks._settings, owner)
        return original, result, locked, task

    def read_live_originals_in_transaction(self, cur, owner, original, native, locked, task, resolved, *,
            verified_tools, event_log=None, root_model_budget=None):
        """Live reads and retention need original bytes. A settled ACK has its own proof."""
        result, inputs = self._read_resolved_originals_in_transaction(cur, owner, original, native, locked, task, resolved,
            event_log=event_log, root_model_budget=root_model_budget, collect_tool_inputs=True)
        pending = inputs.pending_verification(verified_tools)
        if pending is not None:
            return pending
        assert_runtime_owner(cur, self._tasks._settings, owner)
        return result

    def _read_resolved_originals_in_transaction(self, cur, owner, original, native, locked, task, resolved, *,
            event_log=None, root_model_budget=None, collect_tool_inputs=False):
        tasks, binding, settings = self._tasks, owner.binding, self._tasks._settings
        _require(task is not None and task["operation"] in {"case_execute", "case_approval"}
            and task["attempt_id"] == owner.attempt_id and task["worker_id"] == owner.worker_id
            and task["runtime_binding"] == binding.model_dump(mode="json")
            and locked.checkpoint.input_sha256 == original.asset_sha256,
            "Controlled result differs from its durable original task/admission")
        frozen, _, parent, applied, root = resolved
        _require(frozen == original and root['input_payload'] == {"case_execution_input": original.model_dump(mode='json')},
            "Controlled result differs from its frozen original preparation")
        ledger = PostgresFrameworkModelCalls(settings)
        cur.execute(f"SELECT binding_id FROM {ledger.budgets_table} WHERE binding_id=%s FOR SHARE", (binding.binding_id,))
        cur.execute(f"SELECT attempt_id FROM {ledger.calls_table} WHERE binding_id=%s ORDER BY attempt_id FOR SHARE", (binding.binding_id,))
        budget = ledger._snapshot(cur, binding)
        expected = tasks._input_hash("case_execute", {"input": root["input_payload"],
            "runtime_binding_fingerprint": binding.fingerprint, "model_budget": budget.policy.model_dump(mode="json")})
        _require(expected == root["input_hash"] == locked.checkpoint.submission_sha256
            and budget.calls and all(call.phase == "completed" for call in budget.calls),
            "Controlled result has changed original input/budget or unsettled model calls")
        source = RuntimeCheckpointSource(binding=binding, owner_epoch=owner.owner_epoch,
            task_id=owner.task_id, attempt_id=owner.attempt_id, worker_id=owner.worker_id)
        require_native_terminal_original(cur, settings, source, native, original.graph_input)
        sealed = event_log is None
        if sealed:
            read = read_completion(cur, settings, binding, native.proof.model_dump(mode="json"))
            material = read.completion
            _require((material.task_id, material.attempt_id, material.owner_epoch, material.worker_id,
                material.returned_event_offset) == (owner.task_id, owner.attempt_id, owner.owner_epoch, owner.worker_id, 0),
                "Controlled result completion differs from its original producer")
            event_log = read.event_log[:-1]
            root_model_budget = read.event_log[-1]["payload"].get("root_model_budget")
        _require(read_model_budget_material(binding, root_model_budget) == budget,
            "Controlled result root model budget differs from its original ledger")
        _require_ordered_log(binding, event_log, 0)
        _event_references(cur, settings, binding, event_log)
        table = settings.database.postgres_tool_job_table
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (table,))
        jobs = []
        if cur.fetchone()["present"]:
            cur.execute(f"SELECT * FROM {table} WHERE session_id=%s AND turn_id=%s ORDER BY id FOR SHARE",
                (binding.session_id, binding.turn_id))
            jobs = [_job_from_row(row) for row in cur.fetchall()]
        _require(all(job.status.value in {"completed", "partial", "failed", "denied"} for job in jobs),
            "Controlled result has unsettled business ToolJobs")
        # Use the same locked rows for the projection and its external object references.
        inputs = read_original_tool_inputs(cur, settings, jobs, applied) if collect_tool_inputs else None
        outputs = inputs.outputs if inputs is not None else read_projected_job_outputs(cur, settings, jobs)
        materials = read_unapproved_tool_materials(original.graph_input, binding,
            native.values.get("messages", []), jobs, event_log=event_log, projected_outputs=outputs,
            applied_materials=applied)
        result = project_controlled_case_result(original, native, root_model_budget, event_log, materials, parent=parent)
        _require(not sealed or result.state["event_log"] == read.event_log,
            "Controlled result completion differs from its frozen deterministic projection")
        return result, inputs
