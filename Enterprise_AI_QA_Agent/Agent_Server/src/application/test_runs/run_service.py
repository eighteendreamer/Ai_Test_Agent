from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import quote
from uuid import uuid4

from src.application.projects.project_service import ProjectService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.test_cases.case_service import TestCaseService
from src.application.test_runs.run_store import TestRunStore, is_controlled_case_attempt
from src.core.request_context import get_request_context, new_id
from src.application.test_suites.suite_service import TestSuiteService
from src.runtime.store import SessionStore
from src.schemas.run_management import (
    ProjectExecutionSummary,
    LeaseRecoveryResponse,
    RegressionArtifactLink,
    RegressionBatchPage,
    RegressionContext,
    RegressionEvidenceSummary,
    RegressionFailurePage,
    RegressionFailureStatus,
    RegressionFailureSummary,
    RegressionRunCreateRequest,
    RegressionVerificationSummary,
    RunClaimRequest,
    RunClaimResponse,
    RunItemClaim,
    RunItemApprovalWaitRequest,
    RunItemCompleteRequest,
    RunItemCompletion,
    RunItemHeartbeatRequest,
    RunItemCheckpointRequest,
    RunItemLeaseRequest,
    TestCaseResultRecord,
    TestRunAttemptRecord,
    TestRunCreateRequest,
    TestRunDetail,
    TestRunItemRecord,
    TestRunPage,
    TestRunRecord,
    TestRunStats,
    TestRunStatus,
)
from src.schemas.session import ExecutionEvent, ToolApprovalRequest, ToolApprovalStatus
from src.schemas.tool_job import ToolJobRecord, ToolJobStatus
from src.schemas.run_dispatch import RunDispatchTask

if TYPE_CHECKING:
    from src.runtime.postgres_task_outbox import PostgresTaskOutbox


logger = logging.getLogger(__name__)
REGRESSION_EVENT_SOURCE_ID_LIMIT = 100
RECONCILIATION_BATCH_SIZE = 64
_WINDOWS_PATH_PATTERN = re.compile(r"(?i)(?:^|[\s;,(])(?:[a-z]:[\\/])")
_INTERNAL_LOCATION_KEYS = {
    "path",
    "uri",
    "local_path",
    "storage_uri",
    "object_uri",
    "rustfs_uri",
}
_REDACTED = object()


class TestRunService:
    def __init__(
        self,
        *,
        store: TestRunStore,
        project_service: ProjectService,
        suite_service: TestSuiteService,
        test_case_service: TestCaseService,
        session_store: SessionStore | None = None,
        tool_job_service: ToolJobService | None = None,
        clock: Callable[[], datetime] | None = None,
        lease_reaper_interval_seconds: float | None = None,
    ) -> None:
        self._store = store
        self._projects = project_service
        self._suites = suite_service
        self._cases = test_case_service
        self._sessions = session_store
        self._jobs = tool_job_service
        self._clock = clock or _utc_now
        self._lease_reaper_interval_seconds = max(
            0.1,
            float(lease_reaper_interval_seconds or 30.0),
        )
        self._lease_reaper_stop: asyncio.Event | None = None
        self._lease_reaper_task: asyncio.Task | None = None
        self._reconciliation_cursors: dict[str, tuple[datetime, str] | None] = {
            "denied_approvals": None,
            "cancelled_runs": None,
        }
        self._task_outbox: PostgresTaskOutbox | None = None
        self._task_outbox_table: str | None = None
        self._task_stream: str | None = None
        self._agent_regression_service = None

    def set_agent_regression_service(self, service) -> None:
        self._agent_regression_service = service

    def set_task_outbox(
        self,
        outbox: PostgresTaskOutbox,
        *,
        table_name: str,
        stream: str,
    ) -> None:
        """Enable atomic run creation plus durable task publication intent."""
        if not table_name.strip() or not stream.strip():
            raise ValueError("Task outbox table and stream must be configured")
        self._task_outbox = outbox
        self._task_outbox_table = table_name
        self._task_stream = stream

    async def initialize(self) -> None:
        await self._store.initialize()
        recovered = await self._store.recover_all_expired(self._clock())
        if recovered:
            logger.warning(
                "test_run_startup_leases_recovered",
                extra={"recovered_count": recovered},
            )
        for kind, reconcile in (
            ("denied_approvals", self._reconcile_denied_approvals),
            ("cancelled_runs", self._reconcile_cancelled_runs),
        ):
            try:
                await reconcile()
            except Exception:
                logger.exception(
                    "test_run_startup_reconciliation_deferred",
                    extra={"reconciliation_kind": kind},
                )

    async def start_lease_reaper(self) -> None:
        """Start the process-local lease reaper after store initialization."""
        if self._lease_reaper_task is not None and not self._lease_reaper_task.done():
            return
        self._lease_reaper_stop = asyncio.Event()
        self._lease_reaper_task = asyncio.create_task(
            self._lease_reaper_loop(),
            name="test-run-lease-reaper",
        )
        logger.info(
            "test_run_lease_reaper_started",
            extra={"interval_seconds": self._lease_reaper_interval_seconds},
        )

    async def stop_lease_reaper(self) -> None:
        """Stop the lease reaper without leaving a background task behind."""
        task = self._lease_reaper_task
        stop = self._lease_reaper_stop
        self._lease_reaper_task = None
        self._lease_reaper_stop = None
        if task is None:
            return
        if stop is not None:
            stop.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        logger.info("test_run_lease_reaper_stopped")

    async def _lease_reaper_loop(self) -> None:
        stop = self._lease_reaper_stop
        if stop is None:
            return
        while not stop.is_set():
            try:
                await asyncio.wait_for(
                    stop.wait(),
                    timeout=self._lease_reaper_interval_seconds,
                )
            except asyncio.TimeoutError:
                pass
            if stop.is_set():
                return
            try:
                recovered = await self._store.recover_all_expired(self._clock())
                if recovered:
                    logger.warning(
                        "test_run_expired_leases_recovered_online",
                        extra={"recovered_count": recovered},
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("test_run_lease_reaper_iteration_failed")
            for kind, reconcile in (
                ("denied_approvals", self._reconcile_denied_approvals),
                ("cancelled_runs", self._reconcile_cancelled_runs),
            ):
                try:
                    await reconcile()
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.exception(
                        "test_run_reconciliation_retry_failed",
                        extra={"reconciliation_kind": kind},
                    )

    async def create_run(
        self,
        suite_id: str,
        payload: TestRunCreateRequest,
        *,
        created_by: str | None = None,
    ) -> TestRunDetail:
        suite = await self._suites.get(suite_id)
        if suite.suite.status != "active":
            raise ValueError(f"Archived test suite cannot create a run: {suite_id}")
        await self._projects.require_active(suite.suite.project_id)
        case_ids = [item.case_id for item in suite.items]
        version_ids = [item.case_version_id for item in suite.items]
        cases = await self._cases.get_cases(case_ids)
        versions = await self._cases.get_versions(version_ids)
        for suite_item in suite.items:
            case = cases[suite_item.case_id]
            version = versions[suite_item.case_version_id]
            if case.project_id != suite.suite.project_id:
                raise ValueError(
                    f"Test case belongs to another project: {suite_item.case_id}"
                )
            if case.mode_key != payload.mode_key:
                raise ValueError(
                    f"Test suite contains case for another mode: {suite_item.case_id}"
                )
            if version.case_id != case.id:
                raise ValueError(
                    f"Test case version belongs to another case: {version.id}"
                )
        if payload.session_id:
            if self._sessions is None:
                raise RuntimeError("Session integration is not configured for test runs")
            session = await self._sessions.get_session(payload.session_id)
            if session is None:
                raise KeyError(f"Session not found: {payload.session_id}")
            if session.project_id != suite.suite.project_id:
                raise ValueError(
                    f"Session is not bound to test run project: {payload.session_id}"
                )
        now = self._clock()
        run = TestRunRecord(
            id=str(uuid4()),
            project_id=suite.suite.project_id,
            suite_id=suite_id,
            mode_key=payload.mode_key,
            session_id=payload.session_id,
            stats=TestRunStats(total=len(suite.items), queued=len(suite.items)),
            created_by=created_by,
            created_at=now,
            updated_at=now,
        )
        items = [
            TestRunItemRecord(
                id=str(uuid4()),
                run_id=run.id,
                case_id=item.case_id,
                case_version_id=item.case_version_id,
                position=item.position,
                created_at=now,
                updated_at=now,
            )
            for item in suite.items
        ]
        stored = await self._persist_run_with_task(run, items)
        logger.info(
            "test_run_created",
            extra={
                "project_id": run.project_id,
                "run_id": run.id,
                "suite_id": suite_id,
                "mode_key": run.mode_key,
                "item_count": len(items),
            },
        )
        await self._emit(
            run,
            "test_run.created",
            {"run_id": run.id, "suite_id": suite_id, "item_count": len(items)},
        )
        return stored

    async def _persist_run_with_task(
        self,
        run: TestRunRecord,
        items: list[TestRunItemRecord],
    ) -> TestRunDetail:
        """Persist a run and its first dispatch intent in one PG transaction."""
        if self._task_outbox is None:
            return await self._store.create_run(run, items)
        if self._task_outbox_table is None or self._task_stream is None:
            raise RuntimeError("Task outbox is enabled without table/stream configuration")
        create_atomic = getattr(self._store, "create_run_with_outbox", None)
        if create_atomic is None:
            raise RuntimeError(
                "The configured TestRun store does not support atomic outbox creation"
            )
        context = get_request_context()
        task = RunDispatchTask(
            task_id=f"task_test_run_{run.id}",
            request_id=context.request_id if context else new_id("req"),
            trace_id=context.trace_id if context else new_id("trace"),
            project_id=run.project_id,
            session_id=run.session_id,
            run_id=run.id,
        )
        payload = task.model_dump(mode="json")
        stored = await create_atomic(
            run,
            items,
            outbox_table=self._task_outbox_table,
            event_key=f"test_run_dispatch:{run.id}",
            stream=self._task_stream,
            payload=payload,
        )
        logger.info(
            "test_run_created_with_outbox",
            extra={
                "task_id": task.task_id,
                "request_id": task.request_id,
                "trace_id": task.trace_id,
                "run_id": run.id,
                "stream": self._task_stream,
            },
        )
        return stored

    async def get(self, run_id: str) -> TestRunDetail:
        detail = await self._store.get_run(run_id)
        if detail is None:
            raise KeyError(f"Test run not found: {run_id}")
        return detail

    async def get_execution_detail(self, run_id: str, item_id: str, attempt_id: str,
        *, supplied_run: TestRunRecord | None = None) -> TestRunDetail:
        return await self._store.get_execution_detail(run_id, item_id, attempt_id, supplied_run=supplied_run)

    async def create_regression(
        self,
        parent_run_id: str,
        payload: RegressionRunCreateRequest,
        *,
        created_by: str | None = None,
    ) -> TestRunDetail:
        """从原始失败结果创建新运行，永不修改原 Run/Result。"""
        parent, selected_candidates, session_id = await self._prepare_regression(parent_run_id, payload)
        now = self._clock()
        if parent.execution_strategy == "agent":
            if self._agent_regression_service is None:
                raise RuntimeError("Agent 回归计划服务尚未配置，未创建测试运行")
            stored = await self._agent_regression_service.create(parent, selected_candidates, payload,
                session_id=session_id, created_by=created_by)
            run, items = stored.run, stored.items
        else:
            run = TestRunRecord(
                id=str(uuid4()),
                project_id=parent.project_id,
                suite_id=parent.suite_id,
                run_kind="regression",
                mode_key=parent.mode_key,
                session_id=session_id,
                parent_run_id=parent.id,
                stats=TestRunStats(
                    total=len(selected_candidates),
                    queued=len(selected_candidates),
                ),
                created_by=created_by,
                created_at=now,
                updated_at=now,
            )
            items = []
            for position, candidate in enumerate(selected_candidates, start=1):
                items.append(
                    TestRunItemRecord(
                        id=str(uuid4()),
                        run_id=run.id,
                        case_id=candidate.case_id,
                        case_version_id=payload.version_overrides.get(
                            candidate.case_id,
                            candidate.case_version_id,
                        ),
                        position=position,
                        regression_source_result_id=candidate.result_id,
                        created_at=now,
                        updated_at=now,
                    )
                )
            stored = await self._persist_run_with_task(run, items)
        source_result_ids = [
            candidate.result_id
            for candidate in selected_candidates[:REGRESSION_EVENT_SOURCE_ID_LIMIT]
        ]
        source_result_count = len(selected_candidates)
        source_result_ids_truncated = source_result_count > len(source_result_ids)
        logger.info(
            "test_regression_run_created",
            extra={
                "project_id": run.project_id,
                "run_id": run.id,
                "parent_run_id": parent.id,
                "source_result_ids": source_result_ids,
                "source_result_count": source_result_count,
                "source_result_ids_truncated": source_result_ids_truncated,
                "version_override_count": len(payload.version_overrides),
                "item_count": len(items),
            },
        )
        await self._emit(
            run,
            "test_run.regression_created",
            {
                "run_id": run.id,
                "parent_run_id": parent.id,
                "source_result_ids": source_result_ids,
                "source_result_count": source_result_count,
                "source_result_ids_truncated": source_result_ids_truncated,
                "item_count": len(items),
            },
        )
        return stored

    async def _prepare_regression(self, parent_run_id, payload):
        parent = await self._get_run_record(parent_run_id)
        if parent.origin != "native":
            raise ValueError(
                "Imported legacy test runs are read-only and cannot create regression runs: "
                f"{parent_run_id}"
            )
        if parent.status not in {"completed", "cancelled"}:
            raise ValueError(
                f"Only completed or cancelled test runs can create regression: {parent_run_id}"
            )
        await self._projects.require_active(parent.project_id)

        eligible_statuses = {"failed", "error", "blocked"}
        requested_ids = list(dict.fromkeys(payload.result_ids))
        candidates = await self._store.list_regression_candidates(
            run_id=parent_run_id,
            result_ids=requested_ids or None,
        )
        candidates_by_id = {
            candidate.result_id: candidate for candidate in candidates
        }
        if requested_ids:
            missing = [
                result_id
                for result_id in requested_ids
                if result_id not in candidates_by_id
            ]
            if missing:
                raise KeyError(
                    "Regression result does not belong to parent run: " + ", ".join(missing)
                )
            selected_candidates = [
                candidates_by_id[result_id] for result_id in requested_ids
            ]
            ineligible = [
                candidate.result_id
                for candidate in selected_candidates
                if candidate.status not in eligible_statuses
            ]
            if ineligible:
                raise ValueError(
                    "Regression result is not eligible (must be failed/error/blocked): "
                    + ", ".join(ineligible)
                )
        else:
            selected_candidates = [
                candidate
                for candidate in candidates
                if candidate.status in eligible_statuses
            ]
        if not selected_candidates:
            raise ValueError(
                "No failed/error/blocked results available for regression: "
                f"{parent_run_id}"
            )

        session_id = payload.session_id or parent.session_id
        if payload.session_id:
            if self._sessions is None:
                raise RuntimeError("Session integration is not configured for regression runs")
            session = await self._sessions.get_session(payload.session_id)
            if session is None:
                raise KeyError(f"Session not found: {payload.session_id}")
            if session.project_id != parent.project_id:
                raise ValueError(
                    f"Session is not bound to regression project: {payload.session_id}"
                )

        cases: dict[str, object] = {}
        versions: dict[str, object] = {}
        if payload.version_overrides:
            override_case_ids = {
                candidate.case_id for candidate in selected_candidates
            }
            unknown_cases = [
                case_id
                for case_id in payload.version_overrides
                if case_id not in override_case_ids
            ]
            if unknown_cases:
                raise ValueError(
                    "Version override is not part of selected regression results: "
                    + ", ".join(unknown_cases)
                )
            cases = await self._cases.get_cases(list(payload.version_overrides))
            versions = await self._cases.get_versions(list(payload.version_overrides.values()))
            for case_id, version_id in payload.version_overrides.items():
                case = cases[case_id]
                version = versions.get(version_id)
                if version is None or version.case_id != case_id:
                    raise ValueError(
                        "Regression version override does not belong to case: "
                        f"{case_id}/{version_id}"
                    )
                if case.project_id != parent.project_id:
                    raise ValueError(f"Regression case belongs to another project: {case_id}")
                if (
                    case.lifecycle_status != "active"
                    or case.active_version_id != version_id
                ):
                    raise ValueError(
                        "Regression version override must reference the active version: "
                        f"{case_id}/{version_id}"
                    )

        for candidate in selected_candidates:
            if candidate.run_item_position is None:
                raise KeyError(
                    "Regression source run item not found: "
                    f"{candidate.run_item_id}"
                )
        selected_candidates.sort(
            key=lambda candidate: (
                candidate.run_item_position,
                candidate.result_id,
            )
        )
        return parent, selected_candidates, session_id

    async def submit_regression_planning(self, parent_run_id, payload):
        parent = await self._get_run_record(parent_run_id)
        if parent.execution_strategy != "agent":
            raise ValueError("持久回归规划仅用于 Agent 固定用例运行，其他运行使用既有回归入口")
        if self._agent_regression_service is None:
            raise RuntimeError("Agent 回归计划服务尚未配置")
        existing = await self._agent_regression_service.find_submission(parent, payload)
        if existing:
            logger.info("regression_planning_submission_replayed", extra={"project_id": parent.project_id,
                "parent_run_id": parent.id, "task_id": existing.id})
            return existing
        parent, candidates, session_id = await self._prepare_regression(parent_run_id, payload)
        return await self._agent_regression_service.submit(parent, candidates, payload, session_id=session_id)

    async def get_record(self, run_id: str) -> TestRunRecord:
        """读取运行头，供 Worker 热路径使用，避免加载完整运行明细。"""
        return await self._get_run_record(run_id)

    async def execution_summary(self, project_id: str) -> ProjectExecutionSummary:
        await self._projects.get(project_id)
        stats, waiting_reasons = await self._store.project_execution_counts(project_id)
        return ProjectExecutionSummary(project_id=project_id, stats=stats,
            waiting_reasons=waiting_reasons, sampled_at=self._clock())

    async def list(
        self,
        project_id: str,
        *,
        status: TestRunStatus | None,
        limit: int,
        offset: int,
    ) -> TestRunPage:
        await self._projects.get(project_id)
        items, has_more = await self._store.list_runs(
            project_id=project_id,
            status=status,
            limit=limit,
            offset=offset,
        )
        return TestRunPage(items=items, limit=limit, offset=offset, has_more=has_more)

    async def list_regression_failures(
        self,
        project_id: str,
        *,
        failure_status: RegressionFailureStatus | None,
        mode_key: str | None,
        cursor: str | None,
        limit: int,
    ) -> RegressionFailurePage:
        await self._projects.get(project_id)
        cursor_created_at, cursor_id = _decode_regression_cursor(cursor)
        records, has_more = await self._store.list_regression_failures(
            project_id=project_id,
            failure_status=failure_status,
            mode_key=(mode_key or "").strip() or None,
            cursor_created_at=cursor_created_at,
            cursor_id=cursor_id,
            limit=limit,
        )
        cases = await self._cases.get_cases([record.case_id for record in records])
        items = [
            RegressionFailureSummary(
                **record.model_dump(mode="python"),
                case_key=cases[record.case_id].case_key,
                case_title=cases[record.case_id].title,
            )
            for record in records
        ]
        next_cursor = (
            _encode_regression_cursor(records[-1].failed_at, records[-1].source_result_id)
            if has_more and records
            else None
        )
        return RegressionFailurePage(
            items=items,
            limit=limit,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def get_regression_context(self, result_id: str) -> RegressionContext:
        result = await self._store.get_result(result_id)
        if result is None:
            raise KeyError(f"Test result not found: {result_id}")
        if result.status not in {"failed", "error", "blocked"}:
            raise ValueError(
                "Regression context is only available for failed/error/blocked results: "
                f"{result_id}"
            )
        run = await self._get_run_record(result.run_id)
        verification_ids = set(result.verification_ids)
        verification_values = result.actual.get("verification_results", [])
        verifications = []
        if isinstance(verification_values, list):
            for value in verification_values:
                if not isinstance(value, dict):
                    continue
                verification_id = str(value.get("id") or "").strip()
                status = str(value.get("status") or "").strip()
                if not verification_id or verification_id not in verification_ids or not status:
                    continue
                verifications.append(
                    RegressionVerificationSummary(
                        id=verification_id,
                        verifier=_public_text(
                            value.get("verifier"),
                            fallback="verification",
                        ),
                        status=status,
                        summary=_public_text(
                            value.get("summary"),
                            fallback="Verification details redacted",
                        ),
                        assertion_count=_non_negative_int(value.get("assertion_count")),
                        passed_count=_non_negative_int(value.get("passed_count")),
                        failed_count=_non_negative_int(value.get("failed_count")),
                        created_at=_optional_datetime(value.get("created_at")),
                    )
                )
        content_prefix = None
        if run.session_id:
            content_prefix = (
                f"/api/v1/sessions/{quote(run.session_id, safe='')}/artifacts"
            )
        return RegressionContext(
            source_result_id=result.id,
            source_run_id=result.run_id,
            case_id=result.case_id,
            case_version_id=result.case_version_id,
            mode_key=run.mode_key,
            failure_status=result.status,
            summary=_public_text(result.summary, fallback="Failure details redacted"),
            error_message=(
                _public_text(
                    result.error_message,
                    fallback="Internal location redacted",
                )
                if result.error_message
                else None
            ),
            metrics=_public_metrics(result.metrics),
            evidence=[
                RegressionEvidenceSummary(
                    evidence_type=evidence.evidence_type,
                    evidence_id=evidence.evidence_id,
                    label=_public_text(
                        evidence.label,
                        fallback=evidence.evidence_type,
                    ),
                )
                for evidence in result.evidence_refs
            ],
            artifacts=[
                RegressionArtifactLink(
                    artifact_id=artifact_id,
                    content_url=(
                        f"{content_prefix}/{quote(artifact_id, safe='')}/content"
                        if content_prefix
                        else None
                    ),
                )
                for artifact_id in result.artifact_ids
            ],
            verifications=verifications,
            failed_at=result.created_at,
        )

    async def list_regression_batches(
        self,
        result_id: str,
        *,
        cursor: str | None,
        limit: int,
    ) -> RegressionBatchPage:
        result = await self._store.get_result(result_id)
        if result is None:
            raise KeyError(f"Test result not found: {result_id}")
        if result.status not in {"failed", "error", "blocked"}:
            raise ValueError(
                "Regression batches are only available for failed/error/blocked results: "
                f"{result_id}"
            )
        cursor_created_at, cursor_id = _decode_regression_batch_cursor(cursor)
        records, has_more = await self._store.list_regression_batches(
            source_result_id=result_id,
            cursor_created_at=cursor_created_at,
            cursor_id=cursor_id,
            limit=limit,
        )
        next_cursor = (
            _encode_regression_batch_cursor(
                records[-1].created_at,
                records[-1].run_item_id,
            )
            if has_more and records
            else None
        )
        return RegressionBatchPage(
            source_result_id=result_id,
            items=records,
            limit=limit,
            next_cursor=next_cursor,
            has_more=has_more,
        )

    async def claim(self, run_id: str, payload: RunClaimRequest) -> RunClaimResponse:
        run = await self._get_run_record(run_id)
        leases = await self._store.claim_items(
            run_id=run_id,
            worker_id=payload.worker_id,
            limit=payload.limit,
            lease_seconds=payload.lease_seconds,
            now=self._clock(),
        )
        if not leases:
            return RunClaimResponse()
        case_ids = [item.case_id for item, _ in leases]
        version_ids = [item.case_version_id for item, _ in leases]
        cases = await self._cases.get_cases(case_ids)
        versions = await self._cases.get_versions(version_ids)
        claims = [
            RunItemClaim(
                item=item,
                attempt=attempt,
                lease_token=attempt.lease_token,
                case=cases[item.case_id],
                version=versions[item.case_version_id],
            )
            for item, attempt in leases
        ]
        logger.info(
            "test_run_items_claimed",
            extra={
                "project_id": run.project_id,
                "run_id": run_id,
                "worker_id": payload.worker_id,
                "claim_count": len(claims),
                "recovered_count": sum(
                    1 for claim in claims if claim.attempt.recovered_from_attempt_id
                ),
            },
        )
        await self._emit(
            run,
            "test_run.items_claimed",
            {
                "run_id": run_id,
                "worker_id": payload.worker_id,
                "item_ids": [claim.item.id for claim in claims],
                "recovered_attempts": [
                    {
                        "run_item_id": claim.item.id,
                        "attempt_id": claim.attempt.id,
                        "recovered_from_attempt_id": claim.attempt.recovered_from_attempt_id,
                        "checkpoint_version": claim.attempt.checkpoint_version,
                    }
                    for claim in claims
                    if claim.attempt.recovered_from_attempt_id
                ],
            },
        )
        return RunClaimResponse(claims=claims)

    async def start_item(
        self,
        item_id: str,
        payload: RunItemLeaseRequest,
        *, formal_initial: bool = False,
    ) -> TestRunItemRecord:
        # Trusted composition only; the public lease DTO cannot select this
        # readback scope. Keep ordinary store calls on their original signature.
        options = {"formal_initial": True} if formal_initial is True else {}
        item = await self._store.start_item(item_id, payload.lease_token, self._clock(), **options)
        await self._emit_for_item(item, "test_run.item_blocked" if item.status == "blocked" else "test_run.item_started")
        return item

    async def get_item(self, item_id: str) -> TestRunItemRecord:
        item = await self._store.get_item(item_id)
        if item is None:
            raise KeyError(f"Test run item not found: {item_id}")
        return item

    async def get_latest_attempt(self, item_id: str) -> TestRunAttemptRecord | None:
        return await self._store.get_latest_attempt(item_id)

    async def mark_waiting_resource(
        self, item_id: str, lease_token: str, reason: str,
    ) -> TestRunItemRecord:
        item = await self._store.mark_waiting_resource(
            item_id, lease_token, reason, self._clock(),
        )
        logger.info("test_run_item_waiting_resource", extra={
            "run_id": item.run_id,
            "run_item_id": item.id,
            "waiting_reason": item.waiting_reason,
        })
        await self._emit_for_item(item, "test_run.item_waiting_resource")
        return item

    async def save_checkpoint(
        self,
        item_id: str,
        payload: RunItemCheckpointRequest,
    ) -> TestRunAttemptRecord:
        attempt = await self._store.save_checkpoint(
            item_id,
            payload.lease_token,
            payload.checkpoint_key,
            payload.checkpoint_payload,
            payload.checkpoint_version,
            self._clock(),
        )
        logger.info(
            "test_run_item_checkpoint_saved",
            extra={
                "run_id": attempt.run_id,
                "run_item_id": attempt.run_item_id,
                "attempt_id": attempt.id,
                "checkpoint_key": attempt.checkpoint_key,
                "checkpoint_version": attempt.checkpoint_version,
            },
        )
        run = await self._get_run_record(attempt.run_id)
        await self._emit(
            run,
            "test_run.item_checkpoint_saved",
            {
                "run_id": attempt.run_id,
                "run_item_id": attempt.run_item_id,
                "attempt_id": attempt.id,
                "checkpoint_key": attempt.checkpoint_key,
                "checkpoint_version": attempt.checkpoint_version,
            },
        )
        return attempt

    async def get_result(self, result_id: str) -> TestCaseResultRecord:
        result = await self._store.get_result(result_id)
        if result is None:
            raise KeyError(f"Test result not found: {result_id}")
        return result

    async def heartbeat_item(
        self,
        item_id: str,
        payload: RunItemHeartbeatRequest,
    ) -> TestRunItemRecord:
        item = await self._store.heartbeat_item(
            item_id,
            payload.lease_token,
            payload.lease_seconds,
            self._clock(),
        )
        return item

    async def mark_waiting_approval(
        self,
        item_id: str,
        payload: RunItemApprovalWaitRequest,
    ) -> TestRunItemRecord:
        item = await self._store.mark_waiting_approval(
            item_id,
            payload.lease_token,
            payload.approval_id,
            payload.tool_job_id,
            self._clock(),
        )
        logger.info(
            "test_run_item_waiting_approval",
            extra={
                "run_id": item.run_id,
                "run_item_id": item.id,
                "approval_id": payload.approval_id,
                "tool_job_id": payload.tool_job_id,
                "approval_scope_hash": payload.approval_scope_hash,
            },
        )
        await self._emit_for_item(item, "test_run.item_waiting_approval")
        return item

    @property
    def supports_atomic_approval_wait(self) -> bool:
        settings = getattr(self._store, "_settings", None)
        return (
            callable(getattr(self._store, "commit_approval_wait", None))
            and callable(getattr(self._sessions, "save_approval_in_transaction", None))
            and getattr(self._sessions, "_settings", None) == settings
            and self._jobs is not None
            and self._jobs.supports_approval_transaction(settings)
        )

    async def commit_approval_wait(
        self, item_id: str, lease_token: str, approval: ToolApprovalRequest, job: ToolJobRecord,
    ) -> TestRunItemRecord:
        if not self.supports_atomic_approval_wait:
            raise RuntimeError("Atomic approval suspension requires stores in the same PostgreSQL database")
        try:
            item = await self._store.commit_approval_wait(
                item_id, lease_token, approval, job, self._sessions, self._jobs,
            )
        except BaseException:
            logger.exception("test_run_approval_wait_commit_failed", extra={
                "run_item_id": item_id, "approval_id": approval.id, "tool_job_id": job.id,
            })
            raise
        logger.info("test_run_approval_wait_committed", extra={
            "run_id": item.run_id, "run_item_id": item_id,
            "approval_id": approval.id, "tool_job_id": job.id,
        })
        return item

    async def resume_waiting_approval(
        self,
        item_id: str,
        approval_id: str,
        *,
        lease_seconds: int = 90,
    ) -> TestRunItemRecord:
        item = await self._store.resume_waiting_approval(
            item_id,
            approval_id,
            lease_seconds,
            self._clock(),
        )
        logger.info(
            "test_run_item_approval_resume_requested",
            extra={
                "run_id": item.run_id,
                "run_item_id": item.id,
                "approval_id": approval_id,
            },
        )
        await self._emit_for_item(item, "test_run.item_approval_resume_requested")
        return item

    async def complete_item(
        self,
        item_id: str,
        payload: RunItemCompleteRequest,
    ) -> TestCaseResultRecord:
        completion = self.prepare_completion(payload)
        result = await self._store.complete_item(
            item_id,
            payload.lease_token,
            completion,
            self._clock(),
        )
        logger.info(
            "test_run_item_completed",
            extra={
                "run_id": result.run_id,
                "run_item_id": item_id,
                "case_version_id": result.case_version_id,
                "result_id": result.id,
                "status": result.status,
            },
        )
        run = await self._get_run_record(result.run_id)
        await self._emit(
            run,
            "test_run.item_completed",
            {
                "run_id": result.run_id,
                "run_item_id": item_id,
                "result_id": result.id,
                "status": result.status,
            },
        )
        return result

    @staticmethod
    def prepare_completion(payload: RunItemCompleteRequest) -> RunItemCompletion:
        """Original content normalization/hash; contains no lease or write authority."""
        content = payload.model_dump(mode="json", exclude={"lease_token"})
        payload_hash = hashlib.sha256(
            json.dumps(
                content,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        return RunItemCompletion(
            **content,
            payload_hash=payload_hash,
        )

    async def finalize_denied_approval(
        self,
        item_id: str,
        payload: object,
    ) -> TestCaseResultRecord:
        item = await self._store.get_item(item_id)
        if item is None:
            raise KeyError(f"Test run item not found: {item_id}")
        approval_id = str(getattr(payload, "approval_id", "") or item.approval_id or "")
        if not approval_id:
            raise ValueError(f"Denied approval completion has no approval id: {item_id}")
        summary = str(
            getattr(payload, "summary", "")
            or "Security test run item approval denied."
        )
        actual = getattr(payload, "actual", {})
        if not isinstance(actual, dict):
            actual = {}
        actual = dict(actual)
        actual.setdefault("approval_id", approval_id)
        actual.setdefault("approval_status", ToolApprovalStatus.denied.value)
        tool_job_id = getattr(payload, "tool_job_id", None) or item.tool_job_id
        if tool_job_id:
            actual.setdefault("tool_job_id", str(tool_job_id))
        error_message = getattr(payload, "error_message", None) or "approval_denied"
        content = {
            "status": "blocked",
            "summary": summary,
            "actual": actual,
            "evidence_refs": getattr(payload, "evidence_refs", []) or [],
            "artifact_ids": getattr(payload, "artifact_ids", []) or [],
            "verification_ids": getattr(payload, "verification_ids", []) or [],
            "tool_job_id": str(tool_job_id) if tool_job_id else None,
            "metrics": getattr(payload, "metrics", {}) or {},
            "error_message": error_message,
        }
        normalized_content = RunItemCompletion.model_validate(
            {**content, "payload_hash": "0" * 64}
        ).model_dump(mode="json", exclude={"payload_hash"})
        payload_hash = hashlib.sha256(
            json.dumps(
                normalized_content,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        completion = RunItemCompletion(**content, payload_hash=payload_hash)
        result = await self._store.complete_denied_approval(
            item_id,
            approval_id,
            completion,
            self._clock(),
        )
        logger.info(
            "test_run_item_denied_approval_finalized",
            extra={
                "run_id": result.run_id,
                "run_item_id": result.run_item_id,
                "approval_id": approval_id,
                "tool_job_id": result.tool_job_id,
                "result_id": result.id,
                "status": result.status,
            },
        )
        run = await self._get_run_record(result.run_id)
        await self._emit(
            run,
            "test_run.item_approval_denied",
            {
                "run_id": result.run_id,
                "run_item_id": result.run_item_id,
                "approval_id": approval_id,
                "result_id": result.id,
                "status": result.status,
            },
        )
        return result

    async def recover_expired(self, run_id: str) -> LeaseRecoveryResponse:
        run = await self._get_run_record(run_id)
        recovered = await self._store.recover_expired(run_id, self._clock())
        logger.info(
            "test_run_expired_leases_recovered",
            extra={"run_id": run_id, "recovered_count": recovered},
        )
        if recovered:
            await self._emit(
                run,
                "test_run.leases_recovered",
                {"run_id": run_id, "recovered_count": recovered},
            )
        return LeaseRecoveryResponse(recovered_count=recovered)

    async def cancel(self, run_id: str, reason: str) -> TestRunDetail:
        detail = await self._store.cancel_run(run_id, reason, self._clock())
        await self._reconcile_cancelled_resources(detail, reason)
        logger.info(
            "test_run_cancelled",
            extra={"run_id": run_id, "project_id": detail.run.project_id},
        )
        await self._emit(
            detail.run,
            "test_run.cancelled",
            {"run_id": run_id, "reason": reason},
        )
        return detail

    async def reconcile_cancelled_resources(self, run_id: str) -> TestRunDetail:
        detail = await self.get(run_id)
        if detail.run.status != "cancelled":
            raise ValueError(f"Only cancelled test runs can reconcile resources: {run_id}")
        await self._reconcile_cancelled_resources(
            detail,
            detail.run.cancel_reason or "Cancelled by operator",
        )
        refreshed = await self.get(run_id)
        logger.info("test_run_cancelled_resources_reconciled", extra={"run_id": run_id})
        return refreshed

    async def _reconcile_denied_approvals(self) -> None:
        if self._sessions is None:
            return
        items = await self._next_reconciliation_batch(
            self._store.list_waiting_approval_items, "denied_approvals",
        )
        failures: list[str] = []
        for item in items:
            try:
                run = await self._get_run_record(item.run_id)
                if not run.session_id:
                    continue
                approvals = await self._sessions.list_approvals(run.session_id)
                approval = next(
                    (value for value in approvals if value.id == item.approval_id),
                    None,
                )
                if approval is None or approval.status != ToolApprovalStatus.denied:
                    continue
                attempt = await self._store.get_latest_attempt(item.id)
                if attempt is not None and is_controlled_case_attempt(attempt):
                    # A retained human decision is not native delivery/result
                    # proof. Do not attempt generic ToolJob/result mutations or
                    # fail the restart batch on another subsystem's ownership.
                    logger.info("test_run_denied_approval_dedicated_continuation_required", extra={
                        "run_id": item.run_id, "run_item_id": item.id, "attempt_id": attempt.id,
                        "approval_id": approval.id, "recovery_reason": "controlled_case_dedicated_approval_required",
                        "automatic_replay": False})
                    continue
                await self._mark_denied_tool_job(
                    item.tool_job_id,
                    approval_id=approval.id,
                    summary=approval.decision_note or "Security test run item approval denied.",
                )
                await self.finalize_denied_approval(
                    item.id,
                    RunItemCompleteRequest(
                        lease_token=str(item.lease_token or ""),
                        status="blocked",
                        summary=approval.decision_note or "Security test run item approval denied.",
                        error_message="approval_denied",
                        actual={
                            "approval_id": approval.id,
                            "approval_status": ToolApprovalStatus.denied.value,
                            "tool_job_id": item.tool_job_id,
                            "reconciled_after_restart": True,
                        },
                        tool_job_id=item.tool_job_id,
                    ),
                )
            except Exception as exc:
                failures.append(f"{item.id}: {exc}")
                logger.exception(
                    "test_run_denied_approval_reconciliation_failed",
                    extra={"run_item_id": item.id, "approval_id": item.approval_id},
                )
        if failures:
            raise RuntimeError(
                "Test run denied approval reconciliation failed: " + "; ".join(failures)
            )

    async def _reconcile_cancelled_runs(self) -> None:
        items = await self._next_reconciliation_batch(
            self._store.list_cancelled_resource_items, "cancelled_runs",
        )
        run_ids = list(dict.fromkeys(item.run_id for item in items))
        failures: list[str] = []
        for run_id in run_ids:
            try:
                run = await self._get_run_record(run_id)
                await self._reconcile_cancelled_items(
                    run,
                    [item for item in items if item.run_id == run_id],
                    run.cancel_reason or "Cancelled by operator",
                )
            except Exception as exc:
                failures.append(f"{run_id}: {exc}")
                logger.exception(
                    "test_run_cancelled_reconciliation_failed",
                    extra={"run_id": run_id},
                )
        if failures:
            raise RuntimeError(
                "Test run cancelled resource reconciliation failed: "
                + "; ".join(failures)
            )

    async def _next_reconciliation_batch(
        self,
        list_items: Callable[..., Awaitable[list[TestRunItemRecord]]],
        kind: str,
    ) -> list[TestRunItemRecord]:
        after = self._reconciliation_cursors[kind]
        items = await list_items(limit=RECONCILIATION_BATCH_SIZE, after=after)
        if not items and after is not None:
            items = await list_items(limit=RECONCILIATION_BATCH_SIZE, after=None)
        self._reconciliation_cursors[kind] = (
            (items[-1].updated_at, items[-1].id)
            if len(items) == RECONCILIATION_BATCH_SIZE else None
        )
        return items

    async def _reconcile_cancelled_resources(
        self,
        detail: TestRunDetail,
        reason: str,
    ) -> None:
        await self._reconcile_cancelled_items(detail.run, detail.items, reason)

    async def _reconcile_cancelled_items(
        self,
        run: TestRunRecord,
        items: list[TestRunItemRecord],
        reason: str,
    ) -> None:
        failures: list[str] = []
        for item in items:
            if item.resource_cleanup_completed_at is not None:
                continue
            if not item.approval_id and not item.tool_job_id:
                continue
            try:
                if item.approval_id:
                    if self._sessions is None or not run.session_id:
                        raise RuntimeError(
                            f"Approval store unavailable for cancelled run item: {item.id}"
                        )
                    approvals = await self._sessions.list_approvals(run.session_id)
                    approval = next(
                        (value for value in approvals if value.id == item.approval_id),
                        None,
                    )
                    if approval is None:
                        logger.warning(
                            "test_run_cancelled_approval_already_absent",
                            extra={
                                "run_id": run.id,
                                "run_item_id": item.id,
                                "approval_id": item.approval_id,
                            },
                        )
                    elif approval.status == ToolApprovalStatus.pending:
                        await self._sessions.resolve_approval(
                            run.session_id,
                            approval.id,
                            ToolApprovalStatus.denied,
                            reason,
                        )
                if item.tool_job_id:
                    await self._cancel_tool_job(item.tool_job_id, reason)
                await self._store.mark_cancelled_resources_reconciled(
                    item.id,
                    self._clock(),
                )
            except Exception as exc:
                failures.append(f"{item.id}: {exc}")
                logger.exception(
                    "test_run_cancelled_resource_reconciliation_failed",
                    extra={
                        "run_id": run.id,
                        "run_item_id": item.id,
                        "approval_id": item.approval_id,
                        "tool_job_id": item.tool_job_id,
                    },
                )
        if failures:
            raise RuntimeError(
                "Test run cancellation compensation failed: " + "; ".join(failures)
            )

    async def _mark_denied_tool_job(
        self,
        job_id: str | None,
        *,
        approval_id: str,
        summary: str,
    ) -> None:
        if not job_id:
            return
        if self._jobs is None:
            raise RuntimeError(f"ToolJob service unavailable for denied approval: {job_id}")
        job = await self._jobs.get_job(job_id)
        if job is None:
            raise KeyError(f"Tool job not found: {job_id}")
        status = _enum_value(getattr(job, "status", ""))
        if status in {ToolJobStatus.denied.value, ToolJobStatus.cancelled.value}:
            return
        if status in {
            ToolJobStatus.completed.value,
            ToolJobStatus.partial.value,
            ToolJobStatus.failed.value,
        }:
            logger.warning(
                "test_run_denied_approval_job_already_terminal",
                extra={"tool_job_id": job_id, "approval_id": approval_id, "status": status},
            )
            return
        denied = await self._jobs.mark_denied(
            job_id,
            summary=summary,
            output_payload={"status": "denied", "approval_id": approval_id},
        )
        if denied is None:
            raise KeyError(f"Tool job not found while denying: {job_id}")

    async def _cancel_tool_job(self, job_id: str, reason: str) -> None:
        if self._jobs is None:
            raise RuntimeError(f"ToolJob service unavailable for cancelled run: {job_id}")
        job = await self._jobs.get_job(job_id)
        if job is None:
            logger.warning(
                "test_run_cancelled_tool_job_already_absent",
                extra={"tool_job_id": job_id},
            )
            return
        status = _enum_value(getattr(job, "status", ""))
        if status in {
            ToolJobStatus.cancelled.value,
            ToolJobStatus.denied.value,
            ToolJobStatus.completed.value,
            ToolJobStatus.partial.value,
            ToolJobStatus.failed.value,
        }:
            return
        cancelled = await self._jobs.cancel_job(job_id, reason)
        if cancelled is None:
            logger.warning(
                "test_run_cancelled_tool_job_disappeared",
                extra={"tool_job_id": job_id},
            )

    async def _emit_for_item(self, item: TestRunItemRecord, event_type: str) -> None:
        run = await self._get_run_record(item.run_id)
        await self._emit(
            run,
            event_type,
            {"run_id": item.run_id, "run_item_id": item.id, "status": item.status},
        )

    async def _emit(
        self,
        run: TestRunRecord,
        event_type: str,
        payload: dict[str, object],
    ) -> None:
        if self._sessions is None or not run.session_id:
            return
        await self._sessions.append_event(
            run.session_id,
            ExecutionEvent(
                type=event_type,
                session_id=run.session_id,
                timestamp=self._clock(),
                payload=payload,
            ),
        )

    async def _get_run_record(self, run_id: str) -> TestRunRecord:
        run = await self._store.get_run_record(run_id)
        if run is None:
            raise KeyError(f"Test run not found: {run_id}")
        return run


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _enum_value(value: object) -> str:
    return str(getattr(value, "value", value) or "")


def _non_negative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _optional_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _contains_internal_location(value: str) -> bool:
    normalized = value.strip().lower()
    return (
        "rustfs://" in normalized
        or "file://" in normalized
        or bool(_WINDOWS_PATH_PATTERN.search(value))
    )


def _public_text(value: object, *, fallback: str) -> str:
    text = str(value or "").strip()
    if not text or _contains_internal_location(text):
        return fallback
    return text


def _public_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    value = _public_metric_value(metrics)
    return value if isinstance(value, dict) else {}


def _public_metric_value(value: Any) -> Any:
    if isinstance(value, dict):
        public = {}
        for raw_key, child in value.items():
            key = str(raw_key)
            normalized_key = key.strip().lower()
            if (
                normalized_key in _INTERNAL_LOCATION_KEYS
                or normalized_key.endswith("_path")
                or normalized_key.endswith("_uri")
            ):
                continue
            public_child = _public_metric_value(child)
            if public_child is not _REDACTED:
                public[key] = public_child
        return public
    if isinstance(value, list):
        public_items = [_public_metric_value(item) for item in value]
        return [item for item in public_items if item is not _REDACTED]
    if isinstance(value, str) and _contains_internal_location(value):
        return _REDACTED
    return value


def _encode_regression_cursor(created_at: datetime, result_id: str) -> str:
    payload = json.dumps(
        {"created_at": created_at.isoformat(), "result_id": result_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_regression_cursor(cursor: str | None) -> tuple[datetime | None, str | None]:
    if not cursor:
        return None, None
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(
            base64.urlsafe_b64decode((cursor + padding).encode("ascii")).decode("utf-8")
        )
        created_at = datetime.fromisoformat(str(payload["created_at"]))
        result_id = str(payload["result_id"]).strip()
        if created_at.tzinfo is None or not result_id:
            raise ValueError("cursor fields are incomplete")
        return created_at, result_id
    except (
        binascii.Error,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
    ) as exc:
        raise ValueError("Invalid regression pagination cursor") from exc


def _encode_regression_batch_cursor(created_at: datetime, run_item_id: str) -> str:
    payload = json.dumps(
        {"created_at": created_at.isoformat(), "run_item_id": run_item_id},
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_regression_batch_cursor(
    cursor: str | None,
) -> tuple[datetime | None, str | None]:
    if not cursor:
        return None, None
    try:
        padding = "=" * (-len(cursor) % 4)
        payload = json.loads(
            base64.urlsafe_b64decode((cursor + padding).encode("ascii")).decode("utf-8")
        )
        created_at = datetime.fromisoformat(str(payload["created_at"]))
        run_item_id = str(payload["run_item_id"]).strip()
        if created_at.tzinfo is None or not run_item_id:
            raise ValueError("cursor fields are incomplete")
        return created_at, run_item_id
    except (
        binascii.Error,
        json.JSONDecodeError,
        KeyError,
        TypeError,
        UnicodeDecodeError,
        ValueError,
    ) as exc:
        raise ValueError("Invalid regression batch pagination cursor") from exc
