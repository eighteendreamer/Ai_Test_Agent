from __future__ import annotations

import asyncio
from copy import deepcopy
from contextlib import contextmanager
import logging
from datetime import datetime, timezone
from time import monotonic, perf_counter
from uuid import NAMESPACE_URL, uuid5

from src.application.permissions.permission_service import PermissionService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.security.approval_scope_service import ApprovalScopeService
from src.application.security.execution_environment_service import SecurityExecutionEnvironmentService
from src.application.security.target_guard import SecurityTargetGuard
from src.application.test_cases.case_service import TestCaseService
from src.application.test_runs.case_execution import (
    CaseExecutionAdapter,
    CaseExecutionBlockedError,
    resolve_security_case_target,
)
from src.application.security.risk_policy import SecurityRiskPolicy
from src.application.test_runs.run_service import TestRunService
from src.application.test_runs.agent_case_execution import (
    AgentCaseExecutionAdapter, AgentCaseApprovalWait, AgentCaseRecoveryRequired, CHECKPOINT_KEY,
)
from src.schemas.case_execution import AgentCaseExecutionCheckpoint
from src.schemas.agent_task import AgentTaskAccepted
from src.application.observability import LangSmithObservabilityAdapter, TraceContext
from src.application.observability.business_metrics import run_item_execution_seconds
from src.core.request_context import bind_request_context
from src.runtime.store import SessionStore
from src.runtime.task_deferred import TaskDeferred
from src.runtime.resource_lease_manager import ResourceLease, ResourceUnavailable
from src.schemas.run_management import (
    RunItemApprovalDecisionRequest,
    RunItemCompleteRequest,
    RunItemCheckpointRequest,
    RunItemApprovalPending,
    RunItemApprovalWaitRequest,
    RunItemExecuteRequest,
    RunItemHeartbeatRequest,
    RunItemLeaseRequest,
    TestCaseResultRecord,
)
from src.schemas.session import (
    ApprovalDecisionRequest,
    ExecutionEvent,
    ToolApprovalRequest,
    ToolApprovalStatus,
)
from src.schemas.tool_job import ToolJobStatus


logger = logging.getLogger(__name__)


def _extract_run_item_checkpoint(snapshot, item_id: str):
    """Return (snapshot_version, checkpoint) only for the requested run item."""
    if snapshot is None:
        return None
    graph_state = getattr(snapshot, "graph_state", None)
    if not isinstance(graph_state, dict):
        return None
    context_bundle = graph_state.get("context_bundle")
    if not isinstance(context_bundle, dict):
        return None
    if str(context_bundle.get("run_item_id") or context_bundle.get("test_run_item_id") or "") != str(item_id):
        return None
    checkpoint = context_bundle.get("execution_checkpoint")
    if not isinstance(checkpoint, dict):
        for state_key in ("api_testing_state", "security_testing_state"):
            mode_state = context_bundle.get(state_key)
            if isinstance(mode_state, dict):
                checkpoint = mode_state.get("execution_checkpoint")
                if isinstance(checkpoint, dict):
                    break
    if not isinstance(checkpoint, dict):
        return None
    version = int(getattr(snapshot, "version", 0) or 0)
    if version < 1:
        return None
    return version, deepcopy(checkpoint)


class TestRunExecutionService:
    """协调 RunItem 租约、现有 Runner 和结果落库。"""

    def __init__(
        self,
        *,
        run_service: TestRunService,
        test_case_service: TestCaseService,
        adapter: CaseExecutionAdapter,
        session_store: SessionStore | None = None,
        permission_service: PermissionService | None = None,
        tool_job_service: ToolJobService | None = None,
        security_settings: object | None = None,
        lease_heartbeat_interval_seconds: float | None = None,
        observability_service: LangSmithObservabilityAdapter | None = None,
    ) -> None:
        self._runs = run_service
        self._cases = test_case_service
        self._adapter = adapter
        self._sessions = session_store
        self._permissions = permission_service
        self._jobs = tool_job_service
        self._security_risk_policy = SecurityRiskPolicy()
        self._runtime_settings = security_settings
        self._resource_lease_manager = None
        self._security_target_guard = SecurityTargetGuard(security_settings)
        self._security_environment = str(
            getattr(security_settings, "app_env", "testing") or "testing"
        ).strip().lower()
        if self._security_environment == "prod":
            self._security_environment = "production"
        self._approval_scope = ApprovalScopeService()
        self._lease_heartbeat_interval_seconds = lease_heartbeat_interval_seconds
        self._observability = observability_service
        self._agent_adapter: AgentCaseExecutionAdapter | None = None
        self._controlled_case_approval_dispatcher = None
        self._controlled_case_initial_dispatcher = None

    def set_controlled_case_approval_dispatcher(self, dispatcher) -> None:
        self._controlled_case_approval_dispatcher = dispatcher

    def set_controlled_case_initial_dispatcher(self, dispatcher) -> None:
        self._controlled_case_initial_dispatcher = dispatcher

    def set_agent_execution_adapter(self, adapter: AgentCaseExecutionAdapter) -> None:
        self._agent_adapter = adapter

    def set_resource_lease_manager(self, manager) -> None:
        self._resource_lease_manager = manager

    async def execute_item(
        self,
        item_id: str,
        payload: RunItemExecuteRequest,
        *,
        _approval_decision: ApprovalDecisionRequest | None = None,
    ) -> TestCaseResultRecord | RunItemApprovalPending | AgentTaskAccepted:
        execution_clock = monotonic()
        dispatcher = self._controlled_case_initial_dispatcher
        submission, capabilities, enabled = dispatcher.capture_case_submission() if dispatcher is not None else (None, None, False)
        formal_initial = False
        if submission is not None:
            original = await dispatcher.find_case_submission_receipt(item_id, lease_token=payload.lease_token,
                submission=submission, capabilities=capabilities)
            if original is not None:
                if payload.approval_id:
                    raise ValueError("Formal case decisions require the dedicated approval endpoint")
                return original
            if enabled and not payload.approval_id:
                current = await self._runs.get_item(item_id)
                candidate_run = await self._runs.get_record(current.run_id)
                candidate_attempt = await self._runs.get_latest_attempt(item_id)
                formal_initial = (submission.selects_mode(candidate_run)
                    and not (candidate_attempt is not None and candidate_attempt.checkpoint_key == CHECKPOINT_KEY
                        and candidate_attempt.checkpoint_version > 0))
                if formal_initial:
                    submission.require_new_admission(capabilities)
                logger.info("test_run_case_initial_route_selected", extra={"run_id": candidate_run.id,
                    "run_item_id": item_id, "formal_initial": formal_initial, "new_turns_enabled": enabled})
        if (getattr(self._runs, "supports_atomic_approval_wait", False) or self._agent_adapter is not None) and not payload.approval_id:
            current = await self._runs.get_item(item_id)
            if self._agent_adapter is not None and current.result_id:
                record = await self._runs.get_record(current.run_id)
                attempt = await self._runs.get_latest_attempt(item_id)
                if record.execution_strategy == "agent" and attempt and attempt.lease_token == payload.lease_token:
                    return await self._runs.get_result(current.result_id)
            if current.status == "waiting_approval" and current.lease_token == payload.lease_token:
                session_id = None
                summary = "Security test run item is waiting for its existing approval."
                if self._agent_adapter is not None:
                    attempt = await self._runs.get_latest_attempt(item_id)
                    if attempt and attempt.checkpoint_key == CHECKPOINT_KEY:
                        checkpoint = AgentCaseExecutionCheckpoint.model_validate(attempt.checkpoint_payload)
                        session_id = checkpoint.session_id
                        approvals = await self._sessions.list_approvals(session_id)
                        approval = next((entry for entry in approvals if entry.id == current.approval_id), None)
                        if approval is not None:
                            summary = approval.reason
                logger.info("test_run_approval_wait_receipt_replayed", extra={
                    "run_id": current.run_id, "run_item_id": item_id,
                    "approval_id": current.approval_id, "tool_job_id": current.tool_job_id,
                })
                return RunItemApprovalPending(
                    run_id=current.run_id, run_item_id=item_id, attempt_no=current.attempt_no,
                    approval_id=current.approval_id, tool_job_id=current.tool_job_id,
                    session_id=session_id, summary=summary,
                )
        options = {"formal_initial": True} if formal_initial else {}
        try:
            item = await self._runs.start_item(item_id, RunItemLeaseRequest(lease_token=payload.lease_token), **options)
        except ValueError:
            if formal_initial:
                original = await dispatcher.find_case_submission_receipt(item_id, lease_token=payload.lease_token,
                    submission=submission, capabilities=capabilities)
                if original is not None:
                    return original
            raise
        if item.status == "blocked" and item.result_id:
            result = await self._runs.get_result(item.result_id)
            if result.actual.get("business_execution_started") is False and result.actual.get("environment_restriction"):
                logger.info("test_run_environment_block_receipt_returned", extra={"run_id": item.run_id,
                    "run_item_id": item.id, "result_id": result.id})
                return result
            raise ValueError("开始执行返回了没有环境未执行依据的blocked状态")
        run = await self._runs.get_record(item.run_id)
        get_latest_attempt = getattr(self._runs, "get_latest_attempt", None)
        latest_attempt = (
            await get_latest_attempt(item.id)
            if get_latest_attempt is not None
            else None
        )
        latest_attempt = await self._reconcile_session_checkpoint(
            run=run,
            item=item,
            lease_token=payload.lease_token,
            latest_attempt=latest_attempt,
        )
        heartbeat_errors: list[str] = []
        resource_heartbeat_errors: list[str] = []
        resource_leases: list[ResourceLease] = []
        heartbeat_stop = asyncio.Event()
        resource_heartbeat_stop = asyncio.Event()
        resource_heartbeat_task: asyncio.Task | None = None
        heartbeat_task = asyncio.create_task(
            self._keep_item_lease_alive(
                item=item,
                lease_token=payload.lease_token,
                stop_event=heartbeat_stop,
                errors=heartbeat_errors,
            )
        )
        try:
            if formal_initial:
                return await self._execute_with_lease_watch(monitors=[heartbeat_task], run=run, item=item,
                    attempt_id=latest_attempt.id, operation=lambda: dispatcher.submit_case_execution(item.id,
                        lease_token=payload.lease_token, submission=submission, capabilities=capabilities))
            case = await self._cases.get_case(item.case_id)
            version = await self._cases.get_version(item.case_version_id)
            try:
                trusted_context_bundle = {} if run.execution_strategy == "agent" else await self._trusted_case_context(
                    run=run,
                    version=version,
                )
                if latest_attempt and latest_attempt.checkpoint_version:
                    trusted_context_bundle = {
                        **trusted_context_bundle,
                        "execution_checkpoint": {
                            "attempt_id": latest_attempt.id,
                            "recovered_from_attempt_id": latest_attempt.recovered_from_attempt_id,
                            "version": latest_attempt.checkpoint_version,
                            "key": latest_attempt.checkpoint_key,
                            "payload": deepcopy(latest_attempt.checkpoint_payload),
                            "created_at": latest_attempt.checkpoint_at.isoformat()
                            if latest_attempt.checkpoint_at
                            else None,
                        },
                    }
                    logger.info(
                        "test_run_execution_checkpoint_loaded",
                        extra={
                            "run_id": run.id,
                            "run_item_id": item.id,
                            "attempt_id": latest_attempt.id,
                            "checkpoint_version": latest_attempt.checkpoint_version,
                            "checkpoint_key": latest_attempt.checkpoint_key,
                        },
                    )
                pending = None if run.execution_strategy == "agent" else await self._suspend_for_approval_if_required(
                    run=run,
                    case=case,
                    version=version,
                    item=item,
                    lease_token=payload.lease_token,
                    trusted_context_bundle=trusted_context_bundle,
                    approved_approval_id=payload.approval_id,
                )
                if pending is not None:
                    return pending
                if payload.approval_id and run.execution_strategy != "agent":
                    await self._require_approved_item_scope(
                        run=run,
                        case=case,
                        version=version,
                        item=item,
                        approval_id=payload.approval_id,
                        trusted_context_bundle=trusted_context_bundle,
                    )
                    if self._jobs is None:
                        raise RuntimeError("Test run approval ToolJob service is not configured")
                    resumed_job = await self._jobs.request_resume(
                        str(item.tool_job_id or ""),
                        reason="Security test run item approval granted.",
                    )
                    if resumed_job is None:
                        raise RuntimeError(
                            f"Tool job not found for approved execution: {item.tool_job_id}"
                        )
                try:
                    resource_leases = await self._claim_execution_resources(
                        run=run, item=item, version=version,
                        attempt_id=str(getattr(latest_attempt, "id", "") or "") or None,
                    )
                except ResourceUnavailable as exc:
                    await self._runs.mark_waiting_resource(item.id, payload.lease_token, exc.reason)
                    raise TaskDeferred(exc.reason)
                if resource_leases:
                    trusted_context_bundle = {
                        **trusted_context_bundle,
                        "resource_leases": [
                            {"resource_id": lease.resource_id, "resource_type": lease.resource_type,
                             "fencing_token": lease.fencing_token}
                            for lease in resource_leases
                        ],
                    }
                    resource_heartbeat_task = asyncio.create_task(
                        self._keep_resource_leases_alive(
                            run=run,
                            item=item,
                            leases=resource_leases,
                            stop_event=resource_heartbeat_stop,
                            errors=resource_heartbeat_errors,
                        )
                    )
                trace_context = self._build_item_trace_context(
                    run=run,
                    item=item,
                    attempt_id=str(getattr(latest_attempt, "id", "") or ""),
                )
                trace_inputs = {
                    "run_id": run.id,
                    "run_item_id": item.id,
                    "attempt_no": item.attempt_no,
                    "mode_key": run.mode_key,
                }
                trace_scope = self._safe_item_trace_scope(
                    trace_context,
                    run_item_id=item.id,
                    attempt_id=trace_context.attempt_id,
                    thread_id=trace_context.thread_id,
                    inputs=trace_inputs,
                )
                resource_context = (
                    {"resource_id": resource_leases[0].resource_id}
                    if resource_leases
                    else {}
                )
                with bind_request_context(**resource_context):
                    with trace_scope as item_trace:
                        outcome = await self._execute_with_lease_watch(
                            monitors=[task for task in (heartbeat_task, resource_heartbeat_task) if task is not None],
                            case=case,
                            version=version,
                            run=run,
                            item=item,
                            trusted_context_bundle=trusted_context_bundle,
                            attempt_id=str(getattr(latest_attempt, "id", "") or ""),
                            tool_job_id=str(item.tool_job_id or "") if payload.approval_id else "",
                            server_approval_granted=bool(payload.approval_id),
                            **({"approval_id": payload.approval_id, "approval_payload": _approval_decision}
                               if run.execution_strategy == "agent" else {}),
                        )
                        if isinstance(outcome, AgentCaseApprovalWait):
                            approvals = await self._sessions.list_approvals(outcome.session_id)
                            approval = next(entry for entry in approvals if entry.id == outcome.approval_id)
                            await self._runs.mark_waiting_approval(item.id, RunItemApprovalWaitRequest(
                                lease_token=payload.lease_token, approval_id=outcome.approval_id,
                                tool_job_id=outcome.tool_job_id, reason=outcome.summary,
                                approval_scope_hash=approval.metadata["approval_scope_hash"]))
                            return RunItemApprovalPending(run_id=run.id, run_item_id=item.id,
                                attempt_no=item.attempt_no, approval_id=outcome.approval_id,
                                tool_job_id=outcome.tool_job_id, session_id=outcome.session_id, summary=outcome.summary)
                        tool_record = getattr(outcome, "tool_record", None)
                        if tool_record is not None and tool_record.status == "waiting_resource":
                            waiting_reason = str(
                                (tool_record.output or {}).get("waiting_reason")
                                or "resource_unavailable"
                            )
                            await self._runs.mark_waiting_resource(
                                item.id, payload.lease_token, waiting_reason,
                            )
                            raise TaskDeferred(waiting_reason)
                        await self._bind_external_resources(resource_leases, outcome)
                        if item_trace is not None:
                            item_trace.set_outputs(
                                {
                                    "status": outcome.completion.status,
                                    "summary": outcome.completion.summary,
                                    "tool_job_id": outcome.completion.tool_job_id,
                                }
                            )
                completion = outcome.completion.model_copy(
                    update={"lease_token": payload.lease_token}
                )
            except TaskDeferred:
                raise
            except AgentCaseRecoveryRequired as exc:
                attempt = await self._runs.get_latest_attempt(item.id)
                logger.warning("test_run_agent_execution_requires_reconciliation", extra={
                    "run_id": run.id, "run_item_id": item.id, "attempt_id": attempt.id})
                completion = RunItemCompleteRequest(lease_token=payload.lease_token, status="error",
                    summary=str(exc), error_message=str(exc), actual={"execution_recovery_required": True,
                        "execution_checkpoint": deepcopy(attempt.checkpoint_payload)})
                outcome = None
            except CaseExecutionBlockedError as exc:
                logger.warning(
                    "test_run_case_execution_blocked",
                    extra={
                        "project_id": run.project_id,
                        "run_id": run.id,
                        "run_item_id": item.id,
                        "case_version_id": version.id,
                    },
                )
                completion = RunItemCompleteRequest(
                    lease_token=payload.lease_token,
                    status="blocked",
                    summary=f"Test case execution blocked: {exc}",
                    error_message=str(exc),
                    actual={"blocked_reason": str(exc)},
                )
                outcome = None
            except Exception as exc:
                logger.exception(
                    "test_run_case_execution_failed",
                    extra={
                        "project_id": run.project_id,
                        "run_id": run.id,
                        "run_item_id": item.id,
                        "case_version_id": version.id,
                    },
                )
                recovery = {}
                if run.execution_strategy == "agent":
                    attempt = await self._runs.get_latest_attempt(item.id)
                    if attempt and attempt.checkpoint_key == CHECKPOINT_KEY:
                        recovery = {"execution_checkpoint": deepcopy(attempt.checkpoint_payload)}
                completion = RunItemCompleteRequest(
                    lease_token=payload.lease_token,
                    status="error",
                    summary=f"Test case runner failed: {exc}",
                    error_message=str(exc),
                    actual={"runner_error": str(exc), **recovery},
                )
                outcome = None

            if resource_heartbeat_task is not None:
                resource_heartbeat_stop.set()
                resource_heartbeat_task.cancel()
                try:
                    await resource_heartbeat_task
                except asyncio.CancelledError:
                    pass
                resource_heartbeat_task = None

            if heartbeat_errors or resource_heartbeat_errors:
                heartbeat_detail = "; ".join(
                    [*heartbeat_errors[-3:], *resource_heartbeat_errors[-3:]]
                )
                completion = completion.model_copy(
                    update={
                        "status": "error",
                        "summary": "Test case or resource lease heartbeat failed; result is not safe to pass.",
                        "error_message": heartbeat_detail,
                        "actual": {
                            **completion.actual,
                            "lease_heartbeat_error": heartbeat_detail,
                            **(
                                {"resource_lease_heartbeat_error": "; ".join(resource_heartbeat_errors[-3:])}
                                if resource_heartbeat_errors
                                else {}
                            ),
                        },
                    }
                )
                outcome = None

            result = await self._runs.complete_item(item.id, completion)
            run_item_execution_seconds().labels(
                mode_key=run.mode_key, status=completion.status
            ).observe(monotonic() - execution_clock)
            if outcome is not None and outcome.verification_results:
                await self._persist_verifications(
                    run=run,
                    result=result,
                    verifications=outcome.verification_results,
                )
            logger.info(
                "test_run_case_execution_completed",
                extra={
                    "project_id": run.project_id,
                    "run_id": run.id,
                    "run_item_id": item.id,
                    "result_id": result.id,
                    "status": result.status,
                    "tool_job_id": result.tool_job_id,
                },
            )
            return result
        finally:
            heartbeat_stop.set()
            resource_heartbeat_stop.set()
            heartbeat_task.cancel()
            try:
                await heartbeat_task
            except asyncio.CancelledError:
                pass
            if resource_heartbeat_task is not None:
                resource_heartbeat_task.cancel()
                try:
                    await resource_heartbeat_task
                except asyncio.CancelledError:
                    pass
            await self._release_execution_resources(resource_leases)

    async def _execute_with_lease_watch(self, *, monitors: list[asyncio.Task], operation=None, **kwargs):
        # Same FIRST_COMPLETED ownership pattern as RedisTaskWorker._run_handler.
        # Do not start a runner if ownership was lost during admission/approval.
        if any(task.done() for task in monitors):
            raise RuntimeError("Execution lease heartbeat stopped before runner admission")
        if operation is None:
            adapter = self._agent_adapter if kwargs["run"].execution_strategy == "agent" else self._adapter
            if adapter is None:
                raise CaseExecutionBlockedError("Agent execution adapter is not configured")
            operation = lambda: adapter.execute(**kwargs)
        execution = asyncio.create_task(operation())
        try:
            done, _ = await asyncio.wait({execution, *monitors}, return_when=asyncio.FIRST_COMPLETED)
            if any(task in done for task in monitors):
                logger.error("test_run_execution_ownership_lost", extra={
                    "run_id": kwargs["run"].id, "run_item_id": kwargs["item"].id,
                    "attempt_id": kwargs.get("attempt_id"),
                })
                raise RuntimeError("Execution lease heartbeat failed; runner cancelled")
            return await execution
        finally:
            # Await runner cleanup before retiring its slots, including repeated
            # Worker cancellation while a browser or container is closing.
            if not execution.done():
                execution.cancel()
            settled = asyncio.gather(execution, return_exceptions=True)
            cancelled = False
            while not settled.done():
                try:
                    await asyncio.shield(settled)
                except asyncio.CancelledError:
                    cancelled = True
            if cancelled:
                raise asyncio.CancelledError

    async def _claim_execution_resources(self, *, run, item, version, attempt_id: str | None = None) -> list[ResourceLease]:
        manager = self._resource_lease_manager
        if manager is None:
            return []
        # Agent cases are instructions, not legacy mode parameters. The actual
        # browser/Docker tools own their allocations and cleanup receipts.
        arguments = {} if run.execution_strategy == "agent" else version.test_data.get("runner_arguments", {})
        arguments = arguments if isinstance(arguments, dict) else {}
        settings = self._runtime_settings
        owner = str(getattr(item, "lease_owner", None) or "worker")
        common = {
            "worker_id": owner, "lease_seconds": _resource_lease_seconds(settings),
            "project_id": run.project_id, "session_id": run.session_id, "run_id": run.id,
            "run_item_id": item.id, "attempt_id": attempt_id,
        }
        requirements: list[tuple[str, list[str]]] = [("agent", [f"run-item:{item.id}"])]
        account_id = arguments.get("test_account_id") or arguments.get("account_id")
        if account_id:
            requirements.append(("test_account", [str(account_id)]))
        environment_id = arguments.get("environment_id")
        if environment_id:
            requirements.append(("environment", [str(environment_id)]))
        mode = str(run.mode_key)
        docker_backend = str(arguments.get("runner_backend") or "").lower() in {"docker", "container"}
        if mode == "security_testing" and run.execution_strategy != "agent":
            docker_backend = docker_backend or str(getattr(getattr(settings, "security", None), "security_runner_backend", "local")).lower() in {"docker", "container"}
            if SecurityExecutionEnvironmentService(settings=settings).owns_foreground_docker_lifecycle():
                # Reviewed security cases execute a single command profile through
                # the foreground runner, which owns each actual container lease.
                docker_backend = False
        if mode == "performance_testing":
            # Performance owns each actual container at creation, including auto
            # detection and separate smoke/load phases. Do not reserve twice.
            docker_backend = False
        if docker_backend:
            slots = int(getattr(getattr(settings, "orchestration", None), "resource_docker_slots", 10))
            requirements.append(("docker", [f"docker-slot-{index}" for index in range(max(1, slots))]))
        claimed: list[ResourceLease] = []
        try:
            for resource_type, resource_ids in requirements:
                claimed.append(await manager.acquire_first_available(
                    resource_type=resource_type, resource_ids=resource_ids, **common,
                ))
        except BaseException:
            await self._release_execution_resources(claimed)
            raise
        logger.info("test_run_execution_resources_acquired", extra={
            "project_id": run.project_id, "run_id": run.id, "run_item_id": item.id,
            "attempt_id": attempt_id, "worker_id": owner,
            "resources": [{"resource_type": lease.resource_type, "resource_id": lease.resource_id}
                          for lease in claimed],
        })
        return claimed

    async def _release_execution_resources(self, leases: list[ResourceLease]) -> None:
        if self._resource_lease_manager is None:
            return
        for lease in reversed(leases):
            try:
                if not await self._resource_lease_manager.retire(lease):
                    logger.error("test_run_resource_release_rejected", extra={"resource_id": lease.resource_id, "resource_type": lease.resource_type})
            except Exception:
                logger.exception("test_run_resource_release_failed", extra={"resource_id": lease.resource_id, "resource_type": lease.resource_type})

    async def _keep_resource_leases_alive(
        self,
        *,
        run,
        item,
        leases: list[ResourceLease],
        stop_event: asyncio.Event,
        errors: list[str],
    ) -> None:
        """Renew every resource lease while the RunItem owns the resources.

        Resource leases are independent from the PostgreSQL RunItem lease.  A
        long-running case must therefore renew both contracts; otherwise a
        browser, Docker slot, account, or environment can be reclaimed while
        the adapter is still using it. A rejected/failed renewal stops this
        monitor so the execution race cancels the runner and records the error.
        """
        manager = self._resource_lease_manager
        if manager is None or not leases:
            return
        lease_seconds = _resource_lease_seconds(self._runtime_settings)
        interval = self._lease_heartbeat_interval_seconds or min(
            30.0,
            max(1.0, lease_seconds / 3),
        )
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if stop_event.is_set():
                return

            async def renew_one(lease):
                operation_started = perf_counter()
                diagnostics = {
                    "lease_renew_reason": None,
                    "lease_renew_operation_seconds": None,
                    "lease_redis_time_ms": None,
                    "lease_pttl_before_ms": None,
                    "lease_pttl_after_ms": None,
                }
                try:
                    renew_with_diagnostics = getattr(manager, "renew_with_diagnostics", None)
                    renew = getattr(manager, "renew", None)
                    # Keep the public renewal override used by tests and
                    # injected managers observable; the native Redis manager
                    # supplies the detailed atomic lease-loss evidence.
                    native_renew = getattr(type(manager), "renew", None)
                    renew_is_native = native_renew is None or getattr(renew, "__func__", None) is native_renew
                    if renew_with_diagnostics is not None and renew_is_native:
                        outcome = await renew_with_diagnostics(lease, lease_seconds=lease_seconds)
                        renewed = bool(getattr(outcome, "renewed", outcome))
                        diagnostics.update({
                            "lease_renew_reason": getattr(outcome, "reason", None),
                            "lease_renew_operation_seconds": getattr(outcome, "operation_seconds", None),
                            "lease_redis_time_ms": getattr(outcome, "redis_time_ms", None),
                            "lease_pttl_before_ms": getattr(outcome, "pttl_before_ms", None),
                            "lease_pttl_after_ms": getattr(outcome, "pttl_after_ms", None),
                        })
                    else:
                        renewed = await renew(lease, lease_seconds=lease_seconds)
                    return renewed, diagnostics
                except BaseException as exc:
                    diagnostics.update({
                        "lease_renew_reason": "renew_exception",
                        "lease_renew_operation_seconds": perf_counter() - operation_started,
                    })
                    return exc, diagnostics

            results = await asyncio.gather(*(renew_one(lease) for lease in leases))
            for lease, result in zip(leases, results, strict=False):
                renewed, diagnostics = result
                context = {
                    "project_id": getattr(run, "project_id", None),
                    "run_id": getattr(run, "id", None),
                    "run_item_id": getattr(item, "id", None),
                    "attempt_id": lease.attempt_id,
                    "worker_id": lease.worker_id,
                    "resource_id": lease.resource_id,
                    "resource_type": lease.resource_type,
                    "fencing_token": lease.fencing_token,
                    "lease_seconds": lease_seconds,
                }
                context.update(diagnostics)
                if isinstance(renewed, BaseException):
                    if isinstance(renewed, asyncio.CancelledError):
                        raise renewed
                    detail = f"{lease.resource_type}:{lease.resource_id}: {renewed}"
                    errors.append(detail)
                    logger.error(
                        "test_run_resource_lease_heartbeat_failed",
                        extra={
                            **context,
                            "error_type": type(renewed).__name__,
                            "error_message": str(renewed),
                        },
                    )
                    continue
                if renewed:
                    logger.debug(
                        "test_run_resource_lease_heartbeat",
                        extra=context,
                    )
                    continue
                detail = f"{lease.resource_type}:{lease.resource_id}: renewal rejected"
                errors.append(detail)
                logger.error(
                    "test_run_resource_lease_heartbeat_rejected",
                    extra=context,
                )
            if errors:
                return

    async def _bind_external_resources(self, leases: list[ResourceLease], outcome) -> None:
        if self._resource_lease_manager is None or not leases or outcome is None:
            return
        output = getattr(getattr(outcome, "tool_record", None), "output", {})
        if not isinstance(output, dict):
            return
        external_id = next(
            (str(output.get(key)).strip() for key in ("container_id", "container_name", "container_or_cluster")
             if output.get(key)),
            None,
        )
        if not external_id:
            return
        for lease in leases:
            if lease.resource_type == "docker":
                try:
                    await self._resource_lease_manager.bind(lease, external_id)
                except Exception:
                    logger.exception("test_run_resource_binding_failed", extra={
                        "resource_id": lease.resource_id, "resource_type": lease.resource_type,
                        "error_type": "binding_error",
                    })

    async def _reconcile_session_checkpoint(
        self,
        *,
        run,
        item,
        lease_token: str,
        latest_attempt,
    ):
        """Project the latest durable mode checkpoint into the active Attempt.

        Mode runtimes persist their stage checkpoint in the bound session snapshot;
        the run store owns Attempt checkpoints.  Reconcile only when the snapshot
        is explicitly bound to this run item and its version is newer, so a stale
        session cannot overwrite a newer Attempt checkpoint.
        """
        if run.execution_strategy == "agent":
            return latest_attempt
        if self._sessions is None or not getattr(run, "session_id", None):
            return latest_attempt
        get_snapshot = getattr(self._sessions, "get_latest_snapshot", None)
        save_checkpoint = getattr(self._runs, "save_checkpoint", None)
        if get_snapshot is None or save_checkpoint is None:
            return latest_attempt
        snapshot = await get_snapshot(run.session_id)
        checkpoint = _extract_run_item_checkpoint(snapshot, item.id)
        if checkpoint is None:
            return latest_attempt
        snapshot_version, payload = checkpoint
        current_version = int(getattr(latest_attempt, "checkpoint_version", 0) or 0)
        if snapshot_version <= current_version:
            return latest_attempt
        reconciled = await save_checkpoint(
            item.id,
            RunItemCheckpointRequest(
                lease_token=lease_token,
                checkpoint_key="session_execution_checkpoint",
                checkpoint_payload=payload,
                checkpoint_version=snapshot_version,
            ),
        )
        logger.info(
            "test_run_execution_checkpoint_reconciled",
            extra={
                "run_id": run.id,
                "run_item_id": item.id,
                "attempt_id": reconciled.id,
                "checkpoint_version": reconciled.checkpoint_version,
                "source_snapshot_version": snapshot_version,
            },
        )
        return reconciled

    def _build_item_trace_context(self, *, run, item, attempt_id: str) -> TraceContext:
        return TraceContext(
            session_id=str(run.session_id or f"test-run:{run.id}"),
            turn_id=f"test-run-item:{item.id}:attempt:{item.attempt_no}",
            trace_id=f"test-run:{run.id}:item:{item.id}:attempt:{item.attempt_no}",
            project_id=str(run.project_id),
            mode_key=str(run.mode_key),
            test_run_id=str(run.id),
            run_item_id=str(item.id),
            attempt_id=attempt_id,
            thread_id=str(run.session_id or run.id),
            tags=["test_run", str(run.mode_key)],
        )

    @contextmanager
    def _safe_item_trace_scope(
        self,
        context: TraceContext,
        *,
        run_item_id: str,
        attempt_id: str,
        thread_id: str,
        inputs: dict[str, object],
    ):
        """Keep Trace setup/teardown failures isolated from item execution."""
        if self._observability is None:
            yield None
            return

        trace_cm = None
        scope = None
        try:
            trace_cm = self._observability.trace_test_run_item(
                context,
                run_item_id=run_item_id,
                attempt_id=attempt_id,
                thread_id=thread_id,
                inputs=inputs,
            )
            scope = trace_cm.__enter__()
        except Exception:
            logger.exception(
                "test_run_item_observability_start_failed",
                extra={
                    "trace_id": context.trace_id,
                    "run_item_id": run_item_id,
                    "attempt_id": attempt_id,
                },
            )
            yield None
            return

        try:
            yield scope
        except BaseException as exc:
            try:
                trace_cm.__exit__(type(exc), exc, exc.__traceback__)
            except Exception:
                logger.exception(
                    "test_run_item_observability_finish_failed",
                    extra={
                        "trace_id": context.trace_id,
                        "run_item_id": run_item_id,
                        "attempt_id": attempt_id,
                    },
                )
            raise
        else:
            try:
                trace_cm.__exit__(None, None, None)
            except Exception:
                logger.exception(
                    "test_run_item_observability_finish_failed",
                    extra={
                        "trace_id": context.trace_id,
                        "run_item_id": run_item_id,
                        "attempt_id": attempt_id,
                    },
                )

    async def resolve_item_approval(
        self,
        item_id: str,
        payload: RunItemApprovalDecisionRequest,
    ) -> TestCaseResultRecord | RunItemApprovalPending | AgentTaskAccepted:
        if payload.decision not in {
            ToolApprovalStatus.approved,
            ToolApprovalStatus.denied,
        }:
            raise ValueError("Approval decision must be approved or denied.")
        if self._sessions is None or self._jobs is None:
            raise RuntimeError("Test run approval services are not configured")
        item = await self._runs.get_item(item_id)
        if self._controlled_case_approval_dispatcher is not None:
            accepted = await self._controlled_case_approval_dispatcher.submit_case_approval(
                item_id, payload.approval_id, payload)
            if accepted is not None:
                return accepted
        run = await self._runs.get_record(item.run_id)
        if run.execution_strategy == "agent":
            return await self._resolve_agent_approval(item, run, payload)
        if not item.approval_id or not item.tool_job_id:
            raise ValueError(f"Run item has no approval binding: {item_id}")
        if payload.approval_id != item.approval_id:
            raise ValueError(
                f"Approval {payload.approval_id} does not match run item {item_id}."
            )
        run = await self._runs.get_record(item.run_id)
        if not run.session_id:
            raise ValueError(f"Waiting approval run has no bound session: {run.id}")
        approval = await self._find_item_approval(
            session_id=run.session_id,
            item=item,
            approval_id=payload.approval_id,
        )
        if approval.status != ToolApprovalStatus.pending and approval.status != payload.decision:
            raise ValueError(
                f"Run item approval already resolved as {approval.status.value}: {approval.id}"
            )
        if item.result_id:
            return await self._runs.get_result(item.result_id)
        if item.status not in {"waiting_approval", "claimed"}:
            raise ValueError(f"Run item cannot resume approval from {item.status}: {item_id}")
        if payload.decision == ToolApprovalStatus.approved:
            case = await self._cases.get_case(item.case_id)
            version = await self._cases.get_version(item.case_version_id)
            trusted_context_bundle = await self._trusted_case_context(run=run, version=version)
            await self._validate_approval_scope(
                run=run,
                case=case,
                version=version,
                item=item,
                approval=approval,
                trusted_context_bundle=trusted_context_bundle,
            )
        approval_job = await self._jobs.get_job(item.tool_job_id)
        if approval_job is None:
            raise RuntimeError(f"Tool job not found for run item approval: {item.tool_job_id}")
        resolved = approval
        if approval.status == ToolApprovalStatus.pending:
            resolved = await self._sessions.resolve_approval(
                run.session_id,
                approval.id,
                payload.decision,
                payload.reason,
            )
            if resolved.status != payload.decision:
                raise ValueError(
                    f"Run item approval resolved concurrently as {resolved.status.value}: "
                    f"{approval.id}"
                )
        if resolved.status == ToolApprovalStatus.denied:
            denied_job = await self._jobs.mark_denied(
                item.tool_job_id,
                summary=payload.reason or "Security test run item approval denied.",
                output_payload={
                    "status": "denied",
                    "approval_id": approval.id,
                    "run_item_id": item.id,
                },
            )
            if denied_job is None:
                raise RuntimeError(f"Tool job not found for denied approval: {item.tool_job_id}")
            return await self._runs.finalize_denied_approval(
                item.id,
                RunItemCompleteRequest(
                    lease_token=str(item.lease_token or ""),
                    status="blocked",
                    summary=payload.reason or "Security test run item approval denied.",
                    error_message=payload.reason or "approval_denied",
                    actual={
                        "approval_id": approval.id,
                        "approval_status": resolved.status.value,
                        "tool_job_id": item.tool_job_id,
                    },
                    tool_job_id=item.tool_job_id,
                ),
            )
        resumed = await self._runs.resume_waiting_approval(
            item.id,
            approval.id,
        )
        try:
            return await self.execute_item(
                item.id,
                RunItemExecuteRequest(
                    lease_token=str(resumed.lease_token or ""),
                    approval_id=approval.id,
                ),
            )
        except ValueError as exc:
            latest = await self._runs.get_item(item.id)
            if latest.result_id:
                return await self._runs.get_result(latest.result_id)
            raise exc

    async def _resolve_agent_approval(self, item, run, payload):
        if self._agent_adapter is None:
            raise RuntimeError("Agent execution adapter is not configured")
        attempt = await self._runs.get_latest_attempt(item.id)
        if attempt is None or attempt.checkpoint_key != CHECKPOINT_KEY:
            raise ValueError("Agent 运行缺少持久执行检查点")
        checkpoint = AgentCaseExecutionCheckpoint.model_validate(attempt.checkpoint_payload)
        approvals = await self._sessions.list_approvals(checkpoint.session_id)
        approval = next((entry for entry in approvals if entry.id == payload.approval_id), None)
        if (approval is None or approval.metadata.get("source") != "test_run_agent_execution"
            or approval.metadata.get("turn_id") != checkpoint.turn_id
            or approval.metadata.get("tool_job_id") != item.tool_job_id
            or payload.approval_id != item.approval_id):
            raise ValueError("审批不属于当前 Agent 运行条目")
        if approval.status not in {ToolApprovalStatus.pending, payload.decision}:
            raise ValueError("审批已经以不同决定结束")
        if item.result_id:
            return await self._runs.get_result(item.result_id)
        resumed = await self._runs.resume_waiting_approval(item.id, approval.id)
        return await self.execute_item(item.id, RunItemExecuteRequest(
            lease_token=resumed.lease_token, approval_id=approval.id),
            _approval_decision=ApprovalDecisionRequest(decision=payload.decision, reason=payload.reason))

    async def _find_item_approval(
        self,
        *,
        session_id: str,
        item,
        approval_id: str,
    ) -> ToolApprovalRequest:
        if self._sessions is None:
            raise RuntimeError("Session approval store is not configured")
        approvals = await self._sessions.list_approvals(session_id)
        approval = next((value for value in approvals if value.id == approval_id), None)
        if approval is None:
            raise KeyError(f"Approval not found: {approval_id}")
        metadata = approval.metadata if isinstance(approval.metadata, dict) else {}
        if (
            str(metadata.get("run_item_id") or "") != item.id
            or str(metadata.get("tool_job_id") or "") != str(item.tool_job_id or "")
        ):
            raise ValueError(f"Approval does not belong to run item: {item.id}")
        return approval

    async def _require_approved_item_scope(
        self,
        *,
        run,
        case,
        version,
        item,
        approval_id: str,
        trusted_context_bundle: dict,
    ) -> None:
        if not run.session_id or item.approval_id != approval_id or not item.tool_job_id:
            raise CaseExecutionBlockedError("Security approval does not match this run item.")
        approval = await self._find_item_approval(
            session_id=run.session_id,
            item=item,
            approval_id=approval_id,
        )
        if approval.status != ToolApprovalStatus.approved:
            raise CaseExecutionBlockedError("Security approval has not been granted.")
        await self._validate_approval_scope(
            run=run,
            case=case,
            version=version,
            item=item,
            approval=approval,
            trusted_context_bundle=trusted_context_bundle,
        )

    async def _validate_approval_scope(
        self,
        *,
        run,
        case,
        version,
        item,
        approval: ToolApprovalRequest,
        trusted_context_bundle: dict,
    ) -> None:
        invocation = self._adapter.build_invocation(
            case=case,
            version=version,
            run=run,
            item=item,
            trusted_context_bundle=trusted_context_bundle,
        )
        actual_hash = self._approval_scope.build_hash(
            mode_key=run.mode_key,
            tool_key=invocation.tool.key,
            arguments=invocation.call.arguments,
            context=invocation.context.context_bundle,
        )
        expected_hash = str(approval.metadata.get("approval_scope_hash") or "")
        if not expected_hash or actual_hash != expected_hash:
            raise ValueError(f"Security approval scope changed for run item: {item.id}")

    async def _suspend_for_approval_if_required(
        self,
        *,
        run,
        case,
        version,
        item,
        lease_token: str,
        trusted_context_bundle: dict,
        approved_approval_id: str | None,
    ) -> RunItemApprovalPending | None:
        if run.mode_key != "security_testing" or approved_approval_id:
            return None
        runner_arguments = version.test_data.get("runner_arguments", {})
        profile_key = str(
            runner_arguments.get("command_profile")
            if isinstance(runner_arguments, dict)
            else ""
        ).strip()
        if not self._security_risk_policy.requires_approval(profile_key):
            return None
        if self._sessions is None or self._permissions is None or self._jobs is None:
            raise CaseExecutionBlockedError(
                "Security case approval services are not configured."
            )
        invocation = self._adapter.build_invocation(
            case=case,
            version=version,
            run=run,
            item=item,
            trusted_context_bundle=trusted_context_bundle,
        )
        reason = (
            f"Security profile {profile_key} requires explicit approval before "
            f"test run item execution."
        )
        atomic_wait = bool(getattr(self._runs, "supports_atomic_approval_wait", False))
        job_arguments = {
            "tool": invocation.tool,
            "call_id": invocation.call.id,
            "session_id": invocation.context.session_id,
            "turn_id": invocation.context.turn_id,
            "trace_id": invocation.context.trace_id,
            "input_payload": invocation.call.arguments,
            "metadata": {
                "phase": "approval_pending",
                "source": "test_run_case_execution",
                "run_id": run.id,
                "run_item_id": item.id,
                "case_version_id": version.id,
            },
        }
        job = (
            self._jobs.build_job(**job_arguments, once_per_call=True)
            if atomic_wait else await self._jobs.create_job(**job_arguments)
        )
        scope_hash = self._approval_scope.build_hash(
            mode_key=run.mode_key,
            tool_key=invocation.tool.key,
            arguments=invocation.call.arguments,
            context=invocation.context.context_bundle,
        )
        approval = self._permissions.create_approval_request(
            session_id=run.session_id,
            tool=invocation.tool,
            reason=reason,
            metadata={
                "source": "test_run_case_execution",
                "run_id": run.id,
                "run_item_id": item.id,
                "case_id": case.id,
                "case_version_id": version.id,
                "tool_job_id": job.id,
                "call_id": invocation.call.id,
                "approval_mode_key": run.mode_key,
                "approval_scope_hash": scope_hash,
            },
        )
        job_metadata = {
            "approval_id": approval.id, "approval_scope_hash": scope_hash, "run_item_id": item.id,
        }
        if atomic_wait:
            approval.id = str(uuid5(NAMESPACE_URL, f"test-run-approval:{job.id}"))
            job_metadata["approval_id"] = approval.id
            job.status = ToolJobStatus.waiting_approval
            job.summary = reason
            job.metadata.update(job_metadata)
            waiting = await self._runs.commit_approval_wait(item.id, lease_token, approval, job)
        else:
            logger.warning("test_run_approval_wait_non_atomic_compatibility", extra={
                "run_id": run.id, "run_item_id": item.id,
            })
            await self._sessions.save_approval(run.session_id, approval)
            await self._jobs.mark_waiting_approval(
                job.id,
                summary=reason,
                metadata=job_metadata,
            )
            waiting = await self._runs.mark_waiting_approval(
                item.id,
                RunItemApprovalWaitRequest(
                    lease_token=lease_token,
                    approval_id=approval.id,
                    tool_job_id=job.id,
                    reason=reason,
                    approval_scope_hash=scope_hash,
                ),
            )
        logger.info(
            "security_test_run_item_approval_created",
            extra={
                "project_id": run.project_id,
                "run_id": run.id,
                "run_item_id": item.id,
                "approval_id": approval.id,
                "tool_job_id": job.id,
                "profile_key": profile_key,
            },
        )
        return RunItemApprovalPending(
            run_id=run.id,
            run_item_id=item.id,
            attempt_no=waiting.attempt_no,
            approval_id=approval.id,
            tool_job_id=job.id,
            summary=reason,
        )

    async def _keep_item_lease_alive(
        self,
        *,
        item,
        lease_token: str,
        stop_event: asyncio.Event,
        errors: list[str],
    ) -> None:
        lease_seconds = _lease_seconds_from_item(item)
        interval = self._lease_heartbeat_interval_seconds or min(
            30.0,
            max(5.0, lease_seconds / 3),
        )
        while not stop_event.is_set():
            try:
                await asyncio.wait_for(stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if stop_event.is_set():
                return
            try:
                renewed = await self._runs.heartbeat_item(
                    item.id,
                    RunItemHeartbeatRequest(
                        lease_token=lease_token,
                        lease_seconds=lease_seconds,
                    ),
                )
                logger.debug(
                    "test_run_item_lease_heartbeat",
                    extra={
                        "run_id": item.run_id,
                        "run_item_id": item.id,
                        "lease_expires_at": renewed.lease_expires_at,
                    },
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                detail = str(exc)
                errors.append(detail)
                logger.exception(
                    "test_run_item_lease_heartbeat_failed",
                    extra={
                        "run_id": item.run_id,
                        "run_item_id": item.id,
                        "lease_token_present": bool(lease_token),
                    },
                )
                return

    async def _trusted_case_context(self, *, run, version) -> dict:
        if run.mode_key != "security_testing":
            return {}
        if self._sessions is None or not run.session_id:
            raise CaseExecutionBlockedError(
                "Security case execution requires a bound session with verified target authorization."
            )
        runner_arguments = version.test_data.get("runner_arguments", {})
        target = resolve_security_case_target(
            version,
            runner_arguments if isinstance(runner_arguments, dict) else {},
        )
        if not self._security_target_guard.has_allowlist:
            raise CaseExecutionBlockedError(
                "Security case execution requires a configured server security_target_allowlist."
            )
        target_decision = self._security_target_guard.evaluate_target(target)
        if not target_decision.ok or not target_decision.checked_hosts:
            raise CaseExecutionBlockedError(
                "Security case target is outside the server-configured authorization scope."
            )
        grant = {
            "status": "verified",
            "targets": [target],
            "source": "server_security_target_allowlist",
        }
        logger.info(
            "security_case_authorization_verified",
            extra={
                "run_id": run.id,
                "project_id": run.project_id,
                "session_id": run.session_id,
                "target": target,
            },
        )
        context = {
            "trusted_security_authorization": deepcopy(grant),
            "safety_assessment": {
                "authorization_status": "verified",
                "target_scope_status": "in_scope",
                "decision": "allow",
            },
        }
        context["environment"] = self._security_environment
        return context

    async def _persist_verifications(self, *, run, result, verifications) -> None:
        """Verification 同时嵌入 Result，并在真实 Session 存在时写入既有会话存储。"""
        if self._sessions is None or not run.session_id:
            return
        try:
            serialized = [item.model_dump(mode="python") for item in verifications]
            event = ExecutionEvent(
                type="verification.completed",
                session_id=run.session_id,
                timestamp=datetime.now(timezone.utc),
                payload={
                    "run_id": run.id,
                    "run_item_id": result.run_item_id,
                    "result_id": result.id,
                    "verification_ids": [item.id for item in verifications],
                },
            )

            def append_verifications(metadata: dict) -> bool:
                existing = metadata.get("verification_results", [])
                if not isinstance(existing, list):
                    existing = []
                metadata["verification_results"] = [*existing, *serialized]
                return True

            if not await self._sessions.update_metadata_and_append_event(
                run.session_id,
                append_verifications,
                event,
            ):
                raise KeyError(f"Session not found: {run.session_id}")
            logger.info(
                "test_run_verification_session_projected",
                extra={
                    "run_id": run.id,
                    "run_item_id": result.run_item_id,
                    "result_id": result.id,
                    "session_id": run.session_id,
                    "verification_count": len(serialized),
                },
            )
        except Exception:
            # Result.actual 已持久化完整 Verification；会话投影失败必须留日志供补偿任务处理。
            logger.exception(
                "test_run_verification_session_projection_failed",
                extra={
                    "run_id": run.id,
                    "run_item_id": result.run_item_id,
                    "result_id": result.id,
                    "session_id": run.session_id,
                },
            )


def _lease_seconds_from_item(item) -> int:
    expires_at = getattr(item, "lease_expires_at", None)
    if not isinstance(expires_at, datetime):
        return 90
    now = datetime.now(timezone.utc)
    if expires_at.tzinfo is None:
        expires_at = expires_at.replace(tzinfo=timezone.utc)
    return max(15, min(3600, int((expires_at - now).total_seconds())))


def _resource_lease_seconds(settings) -> int:
    """Return the same TTL used by resource acquisition and renewal."""
    orchestration = getattr(settings, "orchestration", None)
    configured = getattr(orchestration, "resource_default_lease_seconds", 300)
    try:
        value = int(configured)
    except (TypeError, ValueError):
        value = 300
    return max(1, value)
