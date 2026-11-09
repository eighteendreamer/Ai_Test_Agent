"""Project native approvals without publishing half of a business identity.

No upstream counterpart (checked: official per-call HITL, existing Session/
ToolJob transaction ports, integration plan §4–5): the framework does not own
business approval records. Reprojection never replaces a human decision or
resets an existing ToolJob.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import logging
from datetime import datetime

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_approval_journal import FrameworkApprovalJournal, FrameworkApprovalRecoveryRequired
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction
from src.schemas.framework_approval import (
    FrameworkToolCallIdentity, NativeToolInterrupt, PreparedFrameworkApproval, approval_value_hash,
    framework_approval_id, framework_tool_call_id,
)
from src.schemas.session import ExecutionEvent, ToolApprovalRequest
from src.schemas.tool_job import ToolJobStatus


logger = logging.getLogger(__name__)


class FrameworkApprovalProjection:
    def __init__(self, settings, *, sessions, jobs):
        if not jobs.supports_approval_transaction(settings) or getattr(sessions, "_settings", None) != settings:
            raise ValueError("Native approval projection requires the shared PostgreSQL ToolJob transaction")
        self._settings, self._sessions, self._jobs = settings, sessions, jobs
        self._journal = FrameworkApprovalJournal(settings)

    async def project(self, owner, proposal):
        return (await self.project_many(owner, [proposal]))[0]

    async def project_many(self, owner, proposals):
        """Commit native siblings together; cancellation does not stop the DB thread."""
        # Keep the worker-only second lease, which is excluded from JSON, and
        # freeze mutable proposal data before handing it to the database thread.
        owner, proposals = deepcopy((owner, proposals))
        try:
            return await asyncio.to_thread(self._project_many, owner, proposals)
        except asyncio.CancelledError:
            logger.warning("framework_approval_projection_cancelled", extra={
                "binding_id": owner.binding.binding_id,
                "recovery_reason": "approval_batch_write_receipt_unknown", "automatic_replay": False})
            raise

    def project_many_in_transaction(self, cur, owner, proposals):
        """Stage a batch in the caller's shared PG transaction, without commit.

        The caller owns transaction setup, rollback on error and any business
        wait/receipt transition. These approvals alone grant no resume or ACK.
        """
        owner, proposals = deepcopy((owner, proposals))
        try:
            results = self._project_batch_in_transaction(cur, owner, proposals)
        except Exception as exc:
            self._log_projection_rejected(owner, exc)
            raise
        logger.info("framework_approval_projection_staged", extra={
            "binding_id": owner.binding.binding_id, "approval_count": len(results),
            "transaction_committed": False})
        return [item for item, _ in results]

    async def load(self, owner, approval_id):
        try:
            return await asyncio.to_thread(self._load, owner, approval_id)
        except Exception as exc:
            logger.warning("framework_approval_projection_load_rejected", extra={
                "binding_id": owner.binding.binding_id, "approval_id": approval_id,
                "error_type": type(exc).__name__})
            raise

    async def find_for_call(self, owner, identity):
        try:
            identity = FrameworkToolCallIdentity.model_validate(identity.model_dump(mode="json"))
            return await asyncio.to_thread(self._load, owner, framework_approval_id(owner.binding, identity), identity)
        except Exception as exc:
            logger.warning("framework_tool_approval_lookup_rejected", extra={
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise

    async def gate_call_ids(self, owner):
        """Freeze existing gate identities before entering synchronous HITL.when."""
        try:
            identities = await asyncio.to_thread(self._gate_call_ids, owner)
        except Exception as exc:
            logger.warning("framework_tool_gate_restore_rejected", extra={
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_tool_gates_restored", extra={
            "binding_id": owner.binding.binding_id, "gate_count": len(identities)})
        return identities

    def _gate_call_ids(self, owner):
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            assert_runtime_owner(cur, self._settings, owner)
            identities = set()
            for link in self._journal.links_in_transaction(cur, owner.binding):
                cur.execute(f"SELECT * FROM {self._settings.database.postgres_approval_table} WHERE id=%s FOR UPDATE",
                    (link.approval_id,))
                self._journal.assert_business_link(owner.binding, link, cur.fetchone())
                if link.business_call_id is None:
                    raise FrameworkApprovalRecoveryRequired("Bound execution requires a complete native business identity")
                identities.add(link.business_call_id)
            return frozenset(identities)

    def _load(self, owner, approval_id, identity=None):
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            assert_runtime_owner(cur, self._settings, owner)
            return self._load_in_transaction(cur, owner, approval_id, identity)

    def _load_in_transaction(self, cur, owner, approval_id, identity=None):
        cur.execute(f"SELECT * FROM {self._settings.database.postgres_approval_table} WHERE id=%s FOR UPDATE", (approval_id,))
        row = cur.fetchone()
        if row is None and identity is not None:
            return None
        link = self._journal.require_link_in_transaction(cur, owner.binding, approval_id, row)
        if identity is not None and any(getattr(link, key) != getattr(identity, key)
            for key in FrameworkToolCallIdentity.model_fields):
            raise FrameworkApprovalRecoveryRequired("Executing tool differs from its native approval identity")
        return ToolApprovalRequest.model_validate(row)

    async def settle_blocked_tool(self, owner, identity, record):
        """Record a current governance denial without rewriting prior execution."""
        try:
            result = await asyncio.to_thread(self._settle_blocked_tool, owner, identity, record)
        except Exception as exc:
            logger.warning("framework_blocked_tool_settlement_rejected", extra={
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_blocked_tool_settled", extra={"binding_id": owner.binding.binding_id,
            "tool_job_id": result[0].id, "status": result[0].status.value, "replayed": result[1]})
        return result

    def _settle_blocked_tool(self, owner, identity, record):
        identity = FrameworkToolCallIdentity.model_validate(identity.model_dump(mode="json"))
        call_id = framework_tool_call_id(owner.binding, identity)
        if record.status != "denied" or record.call_id != call_id:
            raise FrameworkApprovalRecoveryRequired("Blocked tool projection requires a matching governance denial")
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            assert_runtime_owner(cur, self._settings, owner)
            approval = self._load_in_transaction(cur, owner, framework_approval_id(owner.binding, identity), identity)
            if approval is None or approval.status.value == "pending":
                raise FrameworkApprovalRecoveryRequired("Blocked tool has no persisted business decision")
            job = self._jobs.get_job_in_transaction(cur, approval.metadata["tool_job_id"], for_update=True)
            if (job is None or job.session_id != owner.binding.session_id or job.turn_id != owner.binding.turn_id
                or job.call_id != call_id or job.tool_key != identity.tool_name or job.input_payload != identity.arguments):
                raise FrameworkApprovalRecoveryRequired("Blocked tool has no matching original ToolJob")
            if job.status in {ToolJobStatus.completed, ToolJobStatus.partial, ToolJobStatus.failed,
                ToolJobStatus.denied, ToolJobStatus.cancelled}:
                return job, True
            if job.status != ToolJobStatus.waiting_approval or job.started_at is not None:
                raise FrameworkApprovalRecoveryRequired("Started ToolJob must be reconciled before denial projection")
            job.status, job.summary, job.output_payload = ToolJobStatus.denied, record.summary, record.output
            job.updated_at = job.completed_at = datetime.utcnow()
            return self._jobs.save_job_in_transaction(cur, job, framework_owner=owner), False

    @staticmethod
    def _log_projection_rejected(owner, exc):
        logger.warning("framework_approval_projection_rejected", extra={
            "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})

    def _project_many(self, owner, proposals):
        try:
            with postgres_connect(self._settings) as connection, connection.cursor() as cur:
                configure_runtime_owner_transaction(cur, self._settings)
                results = self._project_batch_in_transaction(cur, owner, proposals)
        except Exception as exc:
            self._log_projection_rejected(owner, exc)
            raise
        # Only this port owns commit. Caller-owned staging is not a receipt.
        for projected, reused in results:
            logger.info("framework_approval_projected", extra={"binding_id": owner.binding.binding_id,
                "approval_id": projected.approval.id, "tool_job_id": projected.job.id, "reused": reused})
        return [item for item, _ in results]

    def _project_batch_in_transaction(self, cur, owner, proposals):
        proposals = [PreparedFrameworkApproval.model_validate(item.model_dump(mode="json")) for item in proposals]
        identities = [item.approval.id for item in proposals]
        if len(identities) != len(set(identities)):
            raise FrameworkApprovalRecoveryRequired("Native approval batch contains duplicate business identities")
        case = assert_runtime_owner(cur, self._settings, owner)
        formal_scope = None
        if case is not None and proposals:
            self._require_formal_batch_original(cur, owner, case, proposals)
            # The pure governance candidate is not the authority for formal
            # routing. Use the locked original admission and execution Attempt,
            # never the AgentTask attempt or caller-provided source metadata.
            formal_scope = {"source": "test_run_agent_execution", "project_id": case.checkpoint.project_id,
                "run_id": case.item.run_id, "run_item_id": case.item.id, "attempt_id": case.attempt.id}
            for item in proposals:
                if (any(item.job.metadata.get(key) != value for key, value in formal_scope.items() if key != "source")
                    or any(key in item.approval.metadata and item.approval.metadata[key] != value
                        for key, value in formal_scope.items())):
                    raise FrameworkApprovalRecoveryRequired("Formal approval scope differs from its original admission")
                item.approval.metadata.update(formal_scope)
        results = [self._project_in_transaction(cur, owner, item, formal_scope=formal_scope) for item in proposals]
        # Job/event locks can wait past either lease, including the final item.
        # Recheck on a fresh DB clock after every potentially blocking write.
        assert_runtime_owner(cur, self._settings, owner)
        return results

    def _require_formal_batch_original(self, cur, owner, case, proposals):
        from src.application.deep_agents.native_approval_batch import require_pending_tool_interrupts_original
        from src.schemas.controlled_case_task_input import parse_controlled_case_task_input
        from src.schemas.runtime_binding import RuntimeCheckpointSource

        cur.execute(f"SELECT * FROM {self._settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE",
            (owner.task_id,))
        task = cur.fetchone()
        if (task is None or task['operation'] not in {'case_execute', 'case_approval'}
            or (task["status"], task["attempt_id"], task["worker_id"])
                != ("running", owner.attempt_id, owner.worker_id)
            or task["runtime_binding"] != owner.binding.model_dump(mode="json")):
            raise FrameworkApprovalRecoveryRequired("Formal approval has no original running execution task")
        input_task, versions = task, {1}
        if task['operation'] == 'case_approval':
            from src.runtime.controlled_case_approval_continuation import require_owner_admission

            root_id = require_owner_admission(task, owner)
            cur.execute(f"SELECT * FROM {self._settings.database.postgres_agent_task_table} WHERE id=%s FOR SHARE", (root_id,))
            input_task, versions = cur.fetchone(), {7, 8, 14}
            if (input_task is None or input_task['operation'] != 'case_execute'
                or input_task['status'] != 'completed' or input_task['result_status'] != 'waiting_approval'
                or case.checkpoint.task_id != root_id):
                raise FrameworkApprovalRecoveryRequired("Formal approval generation has no original parked root")
        if (input_task['input_hash'] != case.checkpoint.submission_sha256
            or input_task['runtime_binding'] != owner.binding.model_dump(mode='json')
            or not isinstance(input_task['input_payload'], dict)
            or set(input_task['input_payload']) != {'case_execution_input'}):
            raise FrameworkApprovalRecoveryRequired("Formal approval has no original frozen execution input")
        original = parse_controlled_case_task_input(input_task["input_payload"]["case_execution_input"])
        if (original.asset_sha256 != case.checkpoint.input_sha256 or original.graph_input.binding != owner.binding
            or original.run_item_execution_attempt_id != case.attempt.id
            or original.plan_snapshot_identity != case.checkpoint.plan_snapshot_identity
            or (original.context.project_id, original.context.run_id, original.context.run_item_id)
                != (case.checkpoint.project_id, case.item.run_id, case.item.id)
            or case.attempt.checkpoint_version not in versions):
            raise FrameworkApprovalRecoveryRequired("Formal approval input differs from its original admission")
        source = RuntimeCheckpointSource.model_validate(owner.model_dump(exclude={"owner_token"}))
        require_pending_tool_interrupts_original(cur, self._settings, source, original.graph_input,
            [NativeToolInterrupt.model_validate(item.link.model_dump(include=set(NativeToolInterrupt.model_fields)))
                for item in proposals])

    def _project_in_transaction(self, cur, owner, proposal, *, formal_scope=None):
        binding, link, approval, job = owner.binding, proposal.link, proposal.approval, proposal.job
        native = NativeToolInterrupt.model_validate(link.model_dump(include=set(NativeToolInterrupt.model_fields)))
        call_id = framework_tool_call_id(binding, native)
        self._journal.assert_business_link(binding, link, approval.model_dump(mode="python"))
        if (link.binding_id != binding.binding_id or link.tool_schema_version != binding.tool_schema_version
            or link.business_call_id != call_id
            or approval.id != link.approval_id or approval.id != framework_approval_id(binding, native)
            or approval.status.value != "pending" or approval.resolved_at is not None or approval.decision_note is not None
            or approval.metadata.get("framework_binding_id") != binding.binding_id
            or approval.metadata.get("framework_call_id") != call_id
            or approval.metadata.get("framework_native_identity") != native.model_dump(mode="json")
            or job.id != link.tool_job_id or job.id != self._jobs.call_job_id(binding.session_id, binding.turn_id, call_id)
            or job.session_id != binding.session_id or job.turn_id != binding.turn_id
            or job.call_id != call_id or job.tool_key != link.tool_key or job.input_payload != link.arguments
            or job.status.value != "waiting_approval" or job.started_at is not None or job.completed_at is not None
            or job.metadata.get("framework_binding_id") != binding.binding_id
            or job.metadata.get("framework_native_identity") != native.model_dump(mode="json")):
            raise FrameworkApprovalRecoveryRequired("Native business projection has inconsistent identities")
        cur.execute(f"SELECT * FROM {self._settings.database.postgres_approval_table} WHERE id=%s FOR UPDATE",
            (approval.id,))
        existing = cur.fetchone()
        if existing is not None:
            saved = ToolApprovalRequest.model_validate(existing)
            if (saved.session_id != approval.session_id or saved.tool_key != approval.tool_key
                or (formal_scope is not None and any(saved.metadata.get(key) != value
                    for key, value in formal_scope.items()))
                or any(saved.metadata.get(key) != approval.metadata.get(key) for key in (
                    "turn_id", "call_id", "tool_job_id", "approval_scope_hash", "framework_binding_id",
                    "framework_call_id", "framework_native_identity"))):
                raise FrameworkApprovalRecoveryRequired("Existing approval has a different native projection")
            approval = saved
        stored_job = self._jobs.create_job_if_absent_in_transaction(cur, job, framework_owner=owner)
        if (stored_job.session_id != job.session_id or stored_job.turn_id != job.turn_id
            or stored_job.call_id != job.call_id or stored_job.tool_key != job.tool_key
            or approval_value_hash(stored_job.input_payload) != approval_value_hash(job.input_payload)
            or stored_job.metadata.get("framework_native_identity") != job.metadata["framework_native_identity"]
            or stored_job.metadata.get("framework_binding_id") != binding.binding_id
            or (formal_scope is not None and any(stored_job.metadata.get(key) != value
                for key, value in formal_scope.items() if key != "source"))
            or (existing is None and stored_job.status.value != "waiting_approval")):
            raise FrameworkApprovalRecoveryRequired("Existing ToolJob requires native approval reconciliation")
        if existing is None:
            self._sessions.save_approval_in_transaction(cur, binding.session_id, approval)
        self._journal.link_interrupt_in_transaction(cur, owner, link)
        event = ExecutionEvent(id=f"framework-approval:{approval.id}:created", session_id=binding.session_id,
            type="approval.created", timestamp=approval.created_at,
            payload={"turn_id": binding.turn_id, "approval_id": approval.id, "tool_key": approval.tool_key,
                "tool_name": approval.tool_name, "reason": approval.reason,
                "message": "A tool execution approval request has been created."})
        self._sessions.append_event_in_transaction(cur, binding.session_id, event,
            turn_lease_token=owner.owner_token)
        return PreparedFrameworkApproval(approval=approval, job=stored_job, link=link), existing is not None
