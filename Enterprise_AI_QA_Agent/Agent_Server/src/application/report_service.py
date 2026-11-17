from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.runtime.tool_job_service import ToolJobService
from src.domain.models import SessionRecord
from src.runtime.store import SessionStore
from src.schemas.report import ReportHistoryIndexAction, ReportHistoryIndexResult, ReportListEntry, ReportListPage
from src.schemas.session import SessionSummary
from src.schemas.tool_job import ToolArtifactRecord, ToolJobRecord, ToolJobStatus

logger = logging.getLogger(__name__)

REPORT_MODES = ["code_review", "security_testing", "performance_testing", "api_testing"]
REPORT_TOOLS = {
    "security_testing": "security-scan-runner",
    "performance_testing": "performance-test-runner",
    "api_testing": "api-test-runner",
}


class ReportService:
    def __init__(
        self, *, store: SessionStore, tool_job_service: ToolJobService,
        perf_metrics_store: PerfMetricsStore | None = None,
        artifact_storage_service: ArtifactStorageService | None = None,
    ) -> None:
        self._store = store
        self._tool_job_service = tool_job_service
        self._perf_metrics_store = perf_metrics_store
        self._artifact_storage_service = artifact_storage_service

    @classmethod
    def from_configuration(cls, settings, *, store, tool_job_service, artifact_storage_service,
            framework_capabilities=None):
        """History can remain writable with all graph/SDK execution disabled."""
        if not settings.deep_agents.ai_stream_history_enabled:
            return cls(store=store, tool_job_service=tool_job_service)
        if (framework_capabilities is None or framework_capabilities.release_reference is None
                or artifact_storage_service is None or not artifact_storage_service.enabled):
            logger.error("report_ai_history_composition_rejected", extra={"recovery_reason":"required_history_port_unavailable"})
            raise ValueError("Configured SDK history requires verified release and RustFS")
        logger.info("report_ai_history_configured", extra={
            "framework_release_revision":framework_capabilities.release_reference.source_revision})
        return cls(store=store, tool_job_service=tool_job_service, perf_metrics_store=PerfMetricsStore(settings),
            artifact_storage_service=artifact_storage_service)

    @property
    def ai_stream_history_enabled(self) -> bool:
        return self._perf_metrics_store is not None and self._artifact_storage_service is not None

    async def index_ai_stream_history(self, session_id: str, tool_job_id: str) -> ReportHistoryIndexResult:
        """Explicit derived write using a reliable original; never invoked by GET.

        As in the existing HTTP report-save retry, failure retries persistence
        only. The original report/Job/observation remains unchanged. Production
        assembly must explicitly supply the index and object ports.
        """
        context = {"session_id": session_id, "tool_job_id": tool_job_id, "automatic_replay": False}
        session = await self._store.get_session(session_id)
        job = await self._tool_job_service.get_job(tool_job_id)
        if (session is None or session.id != session_id or job is None
                or job.id != tool_job_id or job.session_id != session_id):
            logger.warning("report_ai_history_source_not_found", extra=context)
            raise KeyError("Original SDK report not found") from None
        refs = job.output_payload.get("artifacts")
        artifacts = [row for row in refs if isinstance(row, dict) and row.get("type") == "ai_stream_load_json"] if isinstance(refs, list) else []
        if (session.mode_key != "performance_testing" or not session.project_id
                or job.tool_key != "performance-test-runner"
                or job.status not in {ToolJobStatus.completed, ToolJobStatus.partial}
                or not {"ai_stream_load_ref", "ai_stream_load_plan"}.intersection(job.input_payload)
                or len(artifacts) != 1 or not str(artifacts[0].get("path") or "").startswith("rustfs://")):
            logger.warning("report_ai_history_source_invalid", extra=context)
            return ReportHistoryIndexResult(tool_job_id=tool_job_id, status="failed",
                retryable=False, reason="original_source_invalid")
        if self._perf_metrics_store is None or self._artifact_storage_service is None:
            logger.info("report_ai_history_index_not_configured", extra=context)
            return ReportHistoryIndexResult(tool_job_id=tool_job_id, status="not_configured", retryable=False)
        try:
            stored = await self._artifact_storage_service.read_object_uri(artifacts[0]["path"])
            # The warehouse owns source/hash/projection validation. Do not
            # rebuild from report text, parse another copy or rerun a load.
            saved = await self._perf_metrics_store.save_ai_stream_report(tool_job_id,
                measurement=stored["content"], project_id=session.project_id)
        except asyncio.CancelledError:
            logger.warning("report_ai_history_index_cancelled", extra=context)
            raise
        except Exception as exc:
            logger.warning("report_ai_history_index_unconfirmed", extra={**context, "error_type": type(exc).__name__})
            return ReportHistoryIndexResult(tool_job_id=tool_job_id, status="failed",
                retryable=True, reason="history_index_unconfirmed")
        confirmed = saved is True
        logger.log(logging.INFO if confirmed else logging.WARNING,
            "report_ai_history_index_confirmed" if confirmed else "report_ai_history_index_unconfirmed", extra=context)
        return ReportHistoryIndexResult(tool_job_id=tool_job_id, status="saved" if confirmed else "failed",
            retryable=not confirmed, reason=None if confirmed else "history_index_unconfirmed")

    async def list_reports_page(
        self, limit: int = 10, offset: int = 0
    ) -> ReportListPage:
        normalized_limit = max(1, min(int(limit or 10), 100))
        normalized_offset = max(int(offset or 0), 0)
        sessions = await self._store.list_sessions(
            limit=normalized_limit + 1,
            offset=normalized_offset,
            mode_keys=REPORT_MODES,
        )
        has_more = len(sessions) > normalized_limit
        visible = sessions[:normalized_limit]

        prepared = [self._prepare_session(item) for item in visible]
        artifact_session_ids = [item[0].id for item in prepared]
        artifact_session_ids.extend(
            report_session_id
            for _, _, _, _, report_session_id in prepared
            if report_session_id
        )
        artifacts = await self._tool_job_service.list_artifacts_for_sessions(
            artifact_session_ids
        )
        artifacts_by_session: dict[str, list[ToolArtifactRecord]] = {}
        for artifact in artifacts:
            artifacts_by_session.setdefault(artifact.session_id, []).append(artifact)

        test_session_ids = [session.id for session in visible if session.mode_key in REPORT_TOOLS]
        latest_jobs = await self._tool_job_service.list_latest_jobs_for_sessions(
            test_session_ids, list(REPORT_TOOLS.values())) if test_session_ids else []
        jobs_by_session_tool = {(job.session_id, job.tool_key): job for job in latest_jobs}

        entries = []
        for session, report_meta, workers, verifications, report_session_id in prepared:
            session_artifacts = artifacts_by_session.get(session.id, [])
            if session.mode_key != "code_review":
                report_meta, workers, verifications = self._prepare_test_report(session, session_artifacts,
                    jobs_by_session_tool.get((session.id, REPORT_TOOLS[session.mode_key])))
                report_session_id = session.id if report_meta.get("ready") else None
            report_artifacts = []
            if report_session_id and report_session_id != session.id:
                report_artifacts = artifacts_by_session.get(report_session_id, [])
            entries.append(
                ReportListEntry(
                    session=self._to_summary(session),
                    artifacts=session_artifacts,
                    verifications=verifications,
                    worker_dispatches=workers,
                    report_meta=report_meta,
                    report_session_id=report_session_id,
                    report_artifacts=report_artifacts,
                    ai_stream_history_action=self._history_index_action(session, report_meta, session_artifacts,
                        jobs_by_session_tool.get((session.id, REPORT_TOOLS.get(session.mode_key)))),
                )
            )

        return ReportListPage(
            items=entries,
            limit=normalized_limit,
            offset=normalized_offset,
            has_more=has_more,
        )

    def _history_index_action(self, session, meta, artifacts, job):
        # This only advertises an existing action. The explicit POST retains
        # source/hash/project validation and never takes authority from GET.
        if (not self.ai_stream_history_enabled or session.mode_key != "performance_testing"
                or not session.project_id or job is None or job.session_id != session.id
                or meta.get("ready") is not True or meta.get("tool_job_id") != job.id
                or job.status not in {ToolJobStatus.completed, ToolJobStatus.partial}
                or not any(a.tool_job_id == job.id and a.session_id == session.id
                    and a.artifact_type == "ai_stream_load_json" for a in artifacts)):
            return None
        return ReportHistoryIndexAction(session_id=session.id, tool_job_id=job.id)

    @staticmethod
    def _prepare_test_report(session: SessionRecord, artifacts: list[ToolArtifactRecord], job: ToolJobRecord | None = None):
        """Bind reports to the newest execution, including attempts with no report."""
        expected = {
            "security_testing": "report_json",
            "performance_testing": "performance_metrics_json",
            "api_testing": "api_test_report_json",
        }.get(session.mode_key, "report_json")
        meta = {"kind": session.mode_key, "ready": False}
        if job is not None:
            meta.update(tool_job_id=job.id, job_status=job.status.value, summary=job.summary)
            if job.status not in {ToolJobStatus.completed, ToolJobStatus.partial, ToolJobStatus.failed,
                ToolJobStatus.denied, ToolJobStatus.cancelled}:
                return meta, [], []
        candidates = sorted((a for a in artifacts if a.artifact_type == expected
            and (job is None or a.tool_job_id == job.id)), key=lambda a: (a.created_at, a.id), reverse=True)
        if not candidates:
            if job is not None:
                logger.info("report_current_attempt_without_report", extra={"session_id": session.id,
                    "tool_job_id": job.id, "job_status": job.status.value, "artifact_type": expected})
            return meta, [], []
        artifact = candidates[0]
        meta["tool_job_id"] = artifact.tool_job_id
        payload = None
        if (session.mode_key in {"api_testing", "security_testing"}
                and job is not None and artifact.tool_job_id == job.id
                and isinstance(job.output_payload, dict)):
            current_report = job.output_payload.get("report")
            if isinstance(current_report, dict):
                payload = current_report
        if payload is None:
            try:
                payload = json.loads(artifact.metadata.get("__content_text") or "")
                if not isinstance(payload, dict):
                    raise ValueError("report JSON is not an object")
            except (ValueError, TypeError):
                logger.warning("report_projection_unavailable", extra={"session_id": session.id,
                    "artifact_id": artifact.id, "artifact_type": expected})
                return meta, [], []
        for field in ("total_tasks", "completed_tasks", "failed_tasks", "skipped_tasks", "total_findings",
            "settlement", "verdict", "metrics_persistence", "passed_checks", "failed_checks"):
            if field in payload:
                meta[field] = payload[field]
        meta.update(kind=session.mode_key, ready=True, tool_job_id=artifact.tool_job_id)
        if session.mode_key == "performance_testing":
            meta["summary"] = str(payload.get("verdict") or "inconclusive")
            return meta, [], []
        if session.mode_key == "api_testing":
            meta["total_tasks"] = payload.get("total_tasks", 0)
            meta["completed_tasks"] = payload.get("completed", 0)
            meta["failed_tasks"] = payload.get("failed", 0)
            meta["skipped_tasks"] = payload.get("skipped", 0)
            meta["summary"] = str(payload.get("summary") or "")
            meta["api_tasks"] = [item for item in payload.get("tasks", []) if isinstance(item, dict)]
            meta["findings"] = [item for item in payload.get("findings", []) if isinstance(item, str)]
            if isinstance(payload.get("evaluation_result"), dict):
                meta["evaluation_result"] = payload["evaluation_result"]
            if isinstance(payload.get("verification_result"), dict):
                meta["verification_result"] = payload["verification_result"]
            return meta, [], []
        meta["summary"] = str(payload.get("executive_summary") or "")
        workers = [{"task_id": str(item.get("task_id") or item.get("activity_id") or ""),
            "agent_key": str(item.get("agent_key") or ""), "description": str(item.get("summary") or ""),
            "status": str(item.get("action") or ""), "completed_at": item.get("completed_at")}
            for item in payload.get("activities", []) if isinstance(item, dict)]
        verdict = payload.get("verification_result")
        verifications = [{"id": artifact.id, "verifier": "security-report-evidence",
            "status": "passed" if verdict.get("passed") is True else "failed",
            "summary": str(verdict.get("summary") or "")} ] if isinstance(verdict, dict) and verdict else []
        return meta, workers, verifications

    @staticmethod
    def _prepare_session(
        session: SessionRecord,
    ) -> tuple[
        SessionRecord,
        dict[str, Any],
        list[dict[str, Any]],
        list[dict[str, Any]],
        str | None,
    ]:
        metadata = session.metadata if isinstance(session.metadata, dict) else {}
        raw_report_meta = metadata.get("code_review_report")
        report_meta = dict(raw_report_meta) if isinstance(raw_report_meta, dict) else {}
        workers = [
            dict(item)
            for item in metadata.get("worker_dispatches", [])
            if isinstance(item, dict)
        ]
        verifications = [
            dict(item)
            for item in metadata.get("verification_results", [])
            if isinstance(item, dict)
        ]
        report_session_id = str(report_meta.get("report_session_id") or "").strip()
        if not report_session_id:
            completion_worker = next(
                (item for item in workers if item.get("is_completion_worker")),
                None,
            )
            report_session_id = str(
                (completion_worker or {}).get("child_session_id") or ""
            ).strip()
        return session, report_meta, workers, verifications, report_session_id or None

    @staticmethod
    def _to_summary(session: SessionRecord) -> SessionSummary:
        return SessionSummary(
            id=session.id,
            title=session.title,
            status=session.status,
            session_mode=session.session_mode,
            runtime_mode=session.runtime_mode,
            mode_key=session.mode_key,
            created_at=session.created_at,
            updated_at=session.updated_at,
        )
