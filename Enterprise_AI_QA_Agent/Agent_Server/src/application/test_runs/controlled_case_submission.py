"""Prepare initial formal input and delegate atomic writes to its Admission.

No upstream counterpart (checked: AgentCaseExecutionAdapter._load,
FrameworkReleaseSubmissionLoader, ControlledCaseRuntime.prepare_input, v4
§9/§12.1): official graphs do not own formal RunItem admission. Compose the
existing preparation ports; do not start an item, execute or schedule here.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
from uuid import NAMESPACE_URL, uuid4, uuid5

from src.application.test_runs.agent_case_context import build_agent_case_context
from src.core.request_context import get_request_context, new_id
from src.runtime.task_deferred import TaskDeferred
from src.schemas.agent_task import AgentTaskCommand, AgentTaskCommandV2, AgentTaskRecord
from src.schemas.framework_graph_input import FrameworkProjectionIdentity
from src.schemas.session import CreateSessionRequest, SendMessageRequest


logger = logging.getLogger(__name__)


class ControlledCaseSubmission:
    """Explicit internal composition, after the existing item-start checks.

    Current materials are needed only for first admission. An original receipt
    is readable without creating another Session or granting execution rights.
    SessionService prepares an unpersisted draft; Admission alone writes it.
    """

    def __init__(self, *, run_service, test_case_service, session_service, session_store,
                 admission, runtime, submission_loader):
        self._runs, self._cases = run_service, test_case_service
        self._sessions, self._store = session_service, session_store
        self._admission, self._runtime, self._loader = admission, runtime, submission_loader

    async def find_receipt(self, item_id, *, lease_token, capabilities):
        return await self._admission.find_receipt(item_id, lease_token=lease_token, capabilities=capabilities)

    @staticmethod
    def _initial_attempt(attempt):
        return (attempt is not None and attempt.checkpoint_version == 0 and attempt.checkpoint_key is None
            and not attempt.checkpoint_payload and attempt.checkpoint_at is None and attempt.recovered_from_attempt_id is None)

    def selects_mode(self, run):
        # Routing does not certify an Attempt. Unknown/recovered originals must
        # reach the strict preparation contract, not become a legacy execution.
        return self._loader is not None and run.execution_strategy == "agent" and run.mode_key in self._loader.mode_keys

    @staticmethod
    def require_new_admission(capabilities):
        if capabilities is None or not capabilities.controlled_case_available:
            raise TaskDeferred("framework_case_execution_unavailable")
        if capabilities.controlled_case_checkpoint_max_version < 1:
            raise TaskDeferred("framework_case_checkpoint_format_unavailable")

    async def submit(self, item_id, *, lease_token, capabilities, new_admission_allowed=None) -> AgentTaskRecord:
        receipt = await self.find_receipt(item_id, lease_token=lease_token, capabilities=capabilities)
        if receipt is not None:
            return receipt
        self.require_new_admission(capabilities)
        if new_admission_allowed is not None and not new_admission_allowed():
            raise TaskDeferred("framework_case_initial_admission_disabled")
        scope = {"run_item_id": item_id, "operation": "formal_initial_submission", "automatic_replay": False}
        try:
            options = {"new_admission_allowed": new_admission_allowed} if new_admission_allowed is not None else {}
            receipt = await self._prepare_and_submit(item_id, lease_token, capabilities, scope, **options)
        except asyncio.CancelledError:
            # An Admission thread may have committed. Preserve its original
            # intent; cancellation is not evidence that SQL rolled back.
            logger.warning("controlled_case_initial_waiter_cancelled", extra={**scope,
                "recovery_reason": "initial_receipt_unknown"})
            raise
        except Exception as exc:
            # Another candidate may have committed during material loading or
            # won admission. Only the original locked receipt can settle this;
            # a miss never permits a different engine or a second execution.
            receipt = await self.find_receipt(item_id, lease_token=lease_token, capabilities=capabilities)
            if receipt is None:
                logger.warning("controlled_case_initial_preparation_failed", extra={**scope,
                    "error_type": type(exc).__name__})
                if isinstance(exc, TaskDeferred):
                    raise
                raise ValueError("Controlled case initial preparation failed") from None
            logger.info("controlled_case_initial_concurrent_receipt_reused", extra={**scope, "task_id": receipt.id})
        logger.info("controlled_case_initial_submission_accepted", extra={**scope,
            "task_id": receipt.id, "session_id": receipt.session_id, "binding_id": receipt.runtime_binding.binding_id})
        return receipt

    async def _prepare_and_submit(self, item_id, lease_token, capabilities, scope, *, new_admission_allowed=None):
        scope["recovery_reason"] = "formal_source"
        item = await self._runs.get_item(item_id)
        run = await self._runs.get_record(item.run_id)
        attempt = await self._runs.get_latest_attempt(item.id)
        if (run.execution_strategy != "agent" or item.status != "running" or item.lease_token != lease_token
            or not self._initial_attempt(attempt) or attempt.status != "running" or attempt.lease_token != lease_token):
            raise ValueError("Initial preparation requires its unstarted original formal execution")
        detail = await self._runs.get_execution_detail(run.id, item.id, attempt.id, supplied_run=run)
        version = await self._cases.get_version(item.case_version_id)
        context = build_agent_case_context(detail, item, version)
        scope.update(run_id=run.id, project_id=run.project_id, execution_id=attempt.id)
        scope["recovery_reason"] = "dedicated_session_draft"
        preferences = {}
        metadata = {"source": "test_run_agent_execution", "run_id": run.id,
            "run_item_id": item.id, "parent_session_id": run.session_id}
        if run.session_id:
            parent = await self._store.get_session(run.session_id)
            if parent is None or parent.project_id != run.project_id:
                raise ValueError("Formal execution parent Session differs from its project")
            preferences = {"session_mode": parent.session_mode, "runtime_mode": parent.runtime_mode,
                "preferred_model": parent.preferred_model}
            metadata.update({key: parent.metadata[key]
                for key in ("environment", "resource_scope", "security_authorization") if key in parent.metadata})
        session = await self._sessions._new_session_record(CreateSessionRequest(
            title=f"用例执行：{context.target_key}", project_id=run.project_id, mode_key=run.mode_key,
            metadata=metadata, **preferences))
        turn_id = str(uuid5(NAMESPACE_URL, f"case-run:{run.id}:{item.id}:{attempt.id}"))
        request = self._sessions._input_orchestrator_service.orchestrate(session,
            SendMessageRequest(content=context.objective, mode_key=run.mode_key, source="test_run.agent_execution"),
            turn_id=turn_id)
        correlation = get_request_context()
        command = AgentTaskCommand(task_id=new_id("task"), session_id=session.id, turn_id=turn_id,
            project_id=run.project_id, run_id=run.id, run_item_id=item.id, reference_id=item.case_version_id,
            request_id=correlation.request_id if correlation else new_id("req"), trace_id=request.trace_id, payload={})
        scope.update(session_id=session.id, turn_id=turn_id, task_id=command.task_id,
            request_id=command.request_id, trace_id=command.trace_id)
        scope["recovery_reason"] = "release_and_models"
        prepared = await self._loader(session, request, command)
        if prepared is None:
            raise ValueError("Formal initial material loader did not select this execution")
        capabilities.require(prepared.binding, operation="case_execute")
        capabilities.require_model_ledger_format("budget", prepared.model_budget.model_dump(mode="json"))
        root = prepared.model_budget.root_configuration(prepared.binding.model_config_fingerprint)
        if root is None:
            raise ValueError("Formal initial preparation has no frozen root model")
        request.runtime_binding, request.model_key = prepared.binding, root.key
        identity = FrameworkProjectionIdentity(binding=prepared.binding, assistant_message_id=str(uuid4()),
            snapshot_id=str(uuid4()), snapshot_version=1, snapshot_created_at=datetime.now(timezone.utc))
        scope["recovery_reason"] = "fixed_runtime_input"
        asset = await self._runtime.prepare_input(session, request, detail=detail, item=item, version=version,
            attempt_id=attempt.id, projection_identity=identity)
        capabilities.require_case_input_format(asset.model_dump(mode="json"))
        command = AgentTaskCommandV2.model_validate({**command.model_dump(mode="json"), "schema_version": 2,
            "operation": "case_execute", "runtime_binding": prepared.binding, "case_execution_input": asset})
        scope["recovery_reason"] = "atomic_admission"
        options = {"new_admission_allowed": new_admission_allowed} if new_admission_allowed is not None else {}
        return await self._admission.submit(command, lease_token=lease_token,
            model_budget=prepared.model_budget, new_session=session, **options)
