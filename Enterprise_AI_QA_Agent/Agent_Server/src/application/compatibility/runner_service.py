from __future__ import annotations

import asyncio
import base64
from copy import deepcopy
from datetime import UTC, datetime
from hashlib import sha256
import json
import logging
import mimetypes
from pathlib import Path
from typing import Any

from src.modes.compatibility_testing_mode.contracts import CompatibilityDispatchPlan, new_id
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from src.schemas.compatibility_runner import (
    CompatibilityArtifactRecord,
    CompatibilityArtifactUploadRequest,
    CompatibilityEnvironmentReport,
    CompatibilityExecutionReport,
    CompatibilityFailureReport,
    CompatibilityModeExecutionEvidence,
    CompatibilityModeExecutionObservation,
    CompatibilityModeExecutionQuery,
    CompatibilityModeExecutionReference,
    CompatibilityQueuedTask,
    CompatibilityRecoverableTaskReport,
    CompatibilityRunnerCleanupRequest,
    CompatibilityRunnerCleanupResponse,
    CompatibilityRunnerHeartbeatRequest,
    CompatibilityRunnerPollResponse,
    CompatibilityRunnerRecord,
    CompatibilityRunnerRegistrationRequest,
    CompatibilityRunnerReportObservation,
    CompatibilityRunnerTaskReportRequest,
    CompatibilityRunnerTaskSummary,
    CompatibilityTaskRequeueRequest,
    CompatibilityTaskRequeueResponse,
    normalize_runner_report_status,
    runner_report_content,
    runner_report_encodings,
    runner_report_metadata,
    runner_report_receipt,
    runner_report_result,
    runner_task_report_metadata,
    RUNNER_DISPATCH_METADATA_KEYS,
    runner_mode_definition,
    runner_mode_definition_sha256,
    runner_mode_evidence_content,
    runner_mode_observation_artifact_id,
    validate_runner_mode_evidence,
    validate_runner_mode_response,
    RUNNER_MODE_OBSERVATION_ID_PREFIX,
)
from src.schemas.tool_runtime import ModelToolCall, is_reserved_tool_argument


logger = logging.getLogger(__name__)
_REPORT_OBSERVATION_ID_PREFIX = "runner-report-observation-"


def _utc_now() -> str:
    return datetime.now(UTC).replace(tzinfo=None).isoformat(timespec="seconds") + "Z"


class CompatibilityRunnerNotFound(KeyError):
    pass


class CompatibilityArtifactContentUnavailable(ValueError):
    """An artifact record exists, but its local content cannot be served."""


class CompatibilityRunnerStateError(RuntimeError):
    """The durable runner catalog cannot be read or committed safely."""


class CompatibilityRunnerReportObserved(PermissionError):
    """The authoritative report is rejected; its separate observation is saved."""

    def __init__(self, detail: str, observation: CompatibilityRunnerReportObservation, *, status_code: int) -> None:
        super().__init__(detail)
        self.observation = observation
        self.status_code = status_code


class CompatibilityModeExecutionAuthorityLost(PermissionError):
    """Stop dispatch; an optional receipt proves observation storage only."""

    def __init__(self, detail: str, *, status_code: int = 409,
                 observation: CompatibilityModeExecutionObservation | None = None) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.observation = observation


class CompatibilityRunnerService:
    def __init__(self, *, settings=None, artifact_storage_service=None) -> None:
        self._settings = settings
        self._orchestration_settings = getattr(settings, "orchestration", settings)
        self._artifact_storage_service = artifact_storage_service
        self._runners: dict[str, CompatibilityRunnerRecord] = {}
        self._tasks: dict[str, CompatibilityQueuedTask] = {}
        self._artifacts: dict[str, CompatibilityArtifactRecord] = {}
        # Retain the last committed JSON value, not aliases to mutable records
        # returned to callers. Failed saves must also undo in-memory changes.
        self._committed_state_json = '{"schema_version": 1, "runners": [], "tasks": [], "artifacts": []}'
        self._shared_catalog = getattr(self._orchestration_settings,
            "compatibility_runner_catalog_mode", "single_process") == "shared_local"
        self._catalog_seen = False
        self._local_artifact_root = (
            Path(__file__).resolve().parents[2] / str(getattr(settings.storage, "artifact_root_dir", "data/artifacts"))
        ).resolve()
        self._local_artifact_root.mkdir(parents=True, exist_ok=True)
        self._data_dir = (
            Path(__file__).resolve().parents[2] / str(getattr(settings, "data_dir", "data")) / "compatibility"
        ).resolve()
        self._state_path = self._data_dir / "runner_state.json"
        self._data_dir.mkdir(parents=True, exist_ok=True)
        self._load_state(recover_interrupted=not self._shared_catalog)
        if self._shared_catalog:
            from src.application.compatibility.catalog_lock import SharedLocalCatalogLock

            self._lock = SharedLocalCatalogLock(self._data_dir / "runner_state.lock.sqlite3",
                lambda: self._load_state(recover_interrupted=False))
        else:
            self._lock = asyncio.Lock()

    async def register_runner(self, payload: CompatibilityRunnerRegistrationRequest) -> CompatibilityRunnerRecord:
        now = _utc_now()
        async with self._lock:
            self._hold_stale_assigned_tasks_locked(now, persist=False)
            existing = self._runners.get(payload.runner_id)
            receipt = self._checked_poll_receipt(existing) if existing else None
            existing_active_task_ids = (
                []
                if existing and self._is_runner_stale(existing)
                else self._active_task_ids_for_runner(payload.runner_id)
            )
            record = CompatibilityRunnerRecord(
                runner_id=payload.runner_id,
                name=payload.name or payload.runner_id,
                os=payload.os,
                capabilities=sorted(set(self._normalize_list(payload.capabilities))),
                devices=payload.devices,
                max_parallel=max(1, int(payload.max_parallel or 1)),
                status="online",
                active_task_ids=existing_active_task_ids,
                registered_at=existing.registered_at if existing else now,
                heartbeat_at=now,
                metadata={
                    **self._reported_runner_metadata(payload.metadata),
                    "artifact_upload_idempotency_version": 1,
                    "poll_request_idempotency_version": 1,
                    "poll_receipt": receipt,
                    "poll_next_sequence": receipt["sequence"] + 1 if receipt else 1,
                    "poll_epoch": existing.metadata.get("poll_epoch") or new_id("poll_epoch") if existing else new_id("poll_epoch"),
                },
            )
            self._runners[record.runner_id] = record
            self._save_state()
            return record

    async def heartbeat(
        self,
        runner_id: str,
        payload: CompatibilityRunnerHeartbeatRequest,
    ) -> CompatibilityRunnerRecord:
        now = _utc_now()
        async with self._lock:
            record = self._runners.get(runner_id)
            if record is None:
                raise KeyError(runner_id)
            self._hold_stale_assigned_tasks_locked(now, persist=False)
            record = self._runners.get(runner_id)
            if record is None:
                raise KeyError(runner_id)
            record = record.model_copy(
                update={
                    "status": payload.status or "online",
                    "active_task_ids": self._active_task_ids_for_runner(runner_id),
                    "heartbeat_at": now,
                    "metadata": {**record.metadata, **self._reported_runner_metadata(payload.metadata)},
                }
            )
            self._runners[runner_id] = record
            self._save_state()
            return record

    async def list_runners(self) -> list[CompatibilityRunnerRecord]:
        async with self._lock:
            self._hold_stale_assigned_tasks_locked()
            runners = [self._effective_runner_record(item) for item in self._runners.values()]
            return sorted(runners, key=lambda item: item.heartbeat_at, reverse=True)

    async def cleanup_offline_runners(
        self,
        payload: CompatibilityRunnerCleanupRequest,
    ) -> CompatibilityRunnerCleanupResponse:
        now = _utc_now()
        older_than_seconds = max(0, int(payload.older_than_seconds or 0))
        wanted_runner_ids = {str(item).strip() for item in payload.runner_ids if str(item).strip()}
        deleted: list[str] = []
        skipped_reasons: dict[str, str] = {}
        async with self._lock:
            recovered_task_ids = self._hold_stale_assigned_tasks_locked(now, persist=False)
            for runner_id, runner in list(self._runners.items()):
                if wanted_runner_ids and runner_id not in wanted_runner_ids:
                    continue
                active_task_ids = self._active_task_ids_for_runner(runner_id)
                if active_task_ids:
                    skipped_reasons[runner_id] = "runner_has_assigned_tasks"
                    continue
                effective_runner = self._effective_runner_record(runner)
                if effective_runner.status not in {"offline", "disabled"}:
                    skipped_reasons[runner_id] = f"runner_status_{effective_runner.status}_not_cleanupable"
                    continue
                age_seconds = self._runner_heartbeat_age_seconds(runner)
                if age_seconds is None:
                    skipped_reasons[runner_id] = "runner_heartbeat_unknown"
                    continue
                if age_seconds < older_than_seconds:
                    skipped_reasons[runner_id] = "runner_not_old_enough"
                    continue
                del self._runners[runner_id]
                deleted.append(runner_id)
            for runner_id in sorted(wanted_runner_ids - set(deleted) - set(skipped_reasons)):
                if runner_id not in self._runners:
                    skipped_reasons.setdefault(runner_id, "runner_not_found")
            if deleted or recovered_task_ids:
                self._save_state()
        return CompatibilityRunnerCleanupResponse(
            deleted_count=len(deleted),
            runner_ids=sorted(deleted),
            skipped_runner_ids=sorted(skipped_reasons),
            skipped_reasons=skipped_reasons,
        )

    async def find_matching_runners(self, selector: dict[str, Any]) -> list[CompatibilityRunnerRecord]:
        async with self._lock:
            matches = [
                runner
                for runner in self._runners.values()
                if not self._is_runner_stale(runner)
                and runner.status in {"online", "busy"}
                and self._runner_matches_selector(runner, selector)
            ]
            return sorted(matches, key=lambda item: (len(item.active_task_ids), item.runner_id))

    async def enqueue_dispatch_plan(self, dispatch_plan: CompatibilityDispatchPlan) -> list[CompatibilityQueuedTask]:
        dispatch_plan = dispatch_plan.model_copy(deep=True)
        now = _utc_now()
        queued: list[CompatibilityQueuedTask] = []
        async with self._lock:
            def conflict(reason, task_id=None):
                logger.warning("compatibility_dispatch_identity_conflict", extra={
                    "dispatch_id": dispatch_plan.dispatch_id, "task_id": task_id, "reason_code": reason,
                })
                raise ValueError("Compatibility dispatch identity conflicts with its original definition.")

            # As with identified polls and report receipts, a repeated identity
            # can reuse only its original definition. Preflight the WHOLE batch
            # before inserting any task, including cross-dispatch collisions.
            incoming = {task.task_id: task for task in dispatch_plan.tasks}
            if len(incoming) != len(dispatch_plan.tasks):
                conflict("duplicate_task_id")
            existing_dispatch_tasks = [
                task for task in self._tasks.values() if task.dispatch_id == dispatch_plan.dispatch_id
            ]
            if existing_dispatch_tasks:
                if set(incoming) != {task.task_id for task in existing_dispatch_tasks}:
                    conflict("task_set_changed")
                for original in existing_dispatch_tasks:
                    task = incoming[original.task_id]
                    metadata = {**runner_report_metadata(task.metadata), "plan_version": dispatch_plan.plan_version}
                    definition = task.model_dump(mode="json", include={"case_ids", "runner_selector", "mode_calls"})
                    # Native dispatcher inputs must also match when omitted
                    # by a replay. Additional report metadata (e.g. executor)
                    # is mutable observation, not a new dispatch definition.
                    metadata_keys = set(metadata) | (set(original.metadata) & RUNNER_DISPATCH_METADATA_KEYS)
                    original_metadata = {key: original.metadata[key] for key in metadata_keys if key in original.metadata}
                    if (original.plan_id != dispatch_plan.plan_id or original.environment_id != task.environment_id
                            or runner_mode_definition_sha256(runner_mode_definition(original))
                                != runner_mode_definition_sha256(definition)
                            or runner_mode_definition_sha256(original_metadata)
                                != runner_mode_definition_sha256(metadata)):
                        conflict("task_definition_changed", task.task_id)
                logger.info("compatibility_dispatch_reused", extra={
                    "dispatch_id": dispatch_plan.dispatch_id, "task_count": len(existing_dispatch_tasks),
                })
                return deepcopy(sorted(existing_dispatch_tasks, key=lambda item: (item.created_at, item.task_id)))
            for task in dispatch_plan.tasks:
                if task.task_id in self._tasks:
                    conflict("task_owned_by_another_dispatch", task.task_id)
            for task in dispatch_plan.tasks:
                queued_task = CompatibilityQueuedTask(
                    task_id=task.task_id,
                    dispatch_id=dispatch_plan.dispatch_id,
                    plan_id=dispatch_plan.plan_id,
                    environment_id=task.environment_id,
                    case_ids=list(task.case_ids),
                    runner_selector=task.runner_selector.model_dump(),
                    mode_calls=[call.model_dump() for call in task.mode_calls],
                    status="queued",
                    created_at=now,
                    updated_at=now,
                    metadata={
                        **runner_report_metadata(task.metadata),
                        "plan_version": dispatch_plan.plan_version,
                        "automatic_retry_count": 0,
                        "automatic_retry_limit": None,
                        "recovery_reason": None,
                        "recovery_required_at": None,
                        "recovery_source": None,
                        "assignment_id": None,
                        "assignment_fencing_required": False,
                        "report_receipt_sha256": None,
                    },
                )
                self._tasks[queued_task.task_id] = queued_task
                queued.append(queued_task)
            if queued:
                self._save_state()
                logger.info("compatibility_dispatch_queued", extra={
                    "dispatch_id": dispatch_plan.dispatch_id, "task_count": len(queued),
                })
        return deepcopy(queued)

    async def poll_tasks(self, runner_id: str, limit: int = 1, *, request_id: str | None = None,
                         sequence: int | None = None, epoch: str | None = None) -> CompatibilityRunnerPollResponse:
        if (request_id is None) != (sequence is None) or (request_id is None) != (epoch is None):
            raise ValueError("Identified poll requires request_id, sequence and epoch.")
        if request_id is not None and (not request_id or not epoch or sequence < 1 or not 1 <= limit <= 20):
            raise ValueError("Invalid identified poll parameters.")
        now = _utc_now()
        async with self._lock:
            self._hold_stale_assigned_tasks_locked(now)
            runner = self._runners.get(runner_id)
            if runner is None:
                raise KeyError(runner_id)
            receipt = self._checked_poll_receipt(runner)
            if request_id is not None:
                if epoch != runner.metadata.get("poll_epoch"):
                    raise PermissionError("Poll epoch no longer identifies this Runner registration.")
                previous_sequence = receipt["sequence"] if receipt else 0
                if sequence == previous_sequence and receipt:
                    if receipt["request_id"] != request_id or receipt["limit"] != limit:
                        raise PermissionError("Poll sequence already belongs to a different request.")
                    logger.info("compatibility_poll_receipt_reused", extra={"runner_id": runner_id, "sequence": sequence})
                    return CompatibilityRunnerPollResponse.model_validate(receipt["response"])
                if sequence != previous_sequence + 1:
                    raise PermissionError("Poll sequence is expired or out of order.")
            active_task_ids_changed = False
            active_task_ids = self._active_task_ids_for_runner(runner_id)
            if active_task_ids != runner.active_task_ids:
                runner = runner.model_copy(update={"active_task_ids": active_task_ids})
                self._runners[runner_id] = runner
                active_task_ids_changed = True
            if self._is_runner_stale(runner) or runner.status not in {"online", "busy"}:
                return self._commit_poll_response(runner, [], request_id=request_id, sequence=sequence,
                                                  limit=limit, state_changed=active_task_ids_changed)
            assigned: list[CompatibilityQueuedTask] = []
            capacity = max(1, runner.max_parallel) - len(runner.active_task_ids)
            effective_limit = max(0, min(max(1, limit), capacity))
            if effective_limit <= 0:
                return self._commit_poll_response(runner, [], request_id=request_id, sequence=sequence,
                                                  limit=limit, state_changed=active_task_ids_changed)

            for task in self._tasks.values():
                if len(assigned) >= effective_limit:
                    break
                if task.status != "queued":
                    continue
                if not self._runner_matches_task(runner, task):
                    continue
                updated = task.model_copy(
                    update={
                        "status": "assigned",
                        "assigned_runner_id": runner_id,
                        "updated_at": now,
                        "metadata": {
                            **task.metadata,
                            "assignment_id": new_id("assignment"),
                            "assignment_fencing_required": runner.metadata.get("assignment_fencing_version") == 1,
                            "report_receipt_sha256": None,
                        },
                    }
                )
                self._tasks[task.task_id] = updated
                assigned.append(updated)

            if assigned:
                runner = runner.model_copy(
                    update={
                        "active_task_ids": sorted(set([*runner.active_task_ids, *[task.task_id for task in assigned]])),
                        "heartbeat_at": now,
                    }
                )
                self._runners[runner_id] = runner
            return self._commit_poll_response(runner, assigned, request_id=request_id, sequence=sequence,
                                              limit=limit, state_changed=bool(active_task_ids_changed or assigned))

    def _commit_poll_response(self, runner: CompatibilityRunnerRecord, tasks: list[CompatibilityQueuedTask], *,
                              request_id: str | None, sequence: int | None, limit: int,
                              state_changed: bool) -> CompatibilityRunnerPollResponse:
        response = CompatibilityRunnerPollResponse(runner_id=runner.runner_id, tasks=tasks)
        if request_id is not None:
            runner = runner.model_copy(update={"metadata": {
                **runner.metadata,
                "poll_receipt": {"request_id": request_id, "sequence": sequence, "limit": limit,
                                 "response": response.model_dump(mode="json")},
                "poll_next_sequence": sequence + 1,
            }})
            self._runners[runner.runner_id] = runner
        if state_changed or request_id is not None:
            self._save_state()
        logger.info("compatibility_poll_committed", extra={
            "runner_id": runner.runner_id, "sequence": sequence, "task_count": len(tasks),
        })
        return response

    def _checked_poll_receipt(self, runner: CompatibilityRunnerRecord) -> dict[str, Any] | None:
        receipt = runner.metadata.get("poll_receipt")
        if receipt is None:
            return None
        try:
            if (not isinstance(receipt, dict) or not isinstance(receipt.get("request_id"), str)
                    or not receipt["request_id"] or type(receipt.get("sequence")) is not int
                    or receipt["sequence"] < 1 or type(receipt.get("limit")) is not int
                    or not 1 <= receipt["limit"] <= 20):
                raise ValueError("Invalid poll receipt fields")
            response = CompatibilityRunnerPollResponse.model_validate(receipt["response"])
            if response.runner_id != runner.runner_id or len(response.tasks) > receipt["limit"]:
                raise ValueError("Invalid poll receipt batch")
        except (ValueError, KeyError):
            logger.error("compatibility_poll_receipt_invalid", extra={"runner_id": runner.runner_id})
            raise CompatibilityRunnerStateError("Compatibility Runner poll receipt is invalid; preserve state for review.") from None
        return receipt

    def _reported_runner_metadata(self, value: dict[str, Any]) -> dict[str, Any]:
        owned_keys = {"poll_receipt", "poll_next_sequence", "poll_request_idempotency_version",
                      "artifact_upload_idempotency_version", "poll_epoch"}
        return {key: item for key, item in value.items() if key not in owned_keys}

    async def report_task(
        self,
        runner_id: str,
        task_id: str,
        payload: CompatibilityRunnerTaskReportRequest,
    ) -> CompatibilityQueuedTask:
        now = _utc_now()
        status = normalize_runner_report_status(payload.status)
        receipt = runner_report_receipt(payload)
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            try:
                self._ensure_runner_can_write_task(runner_id, task)
                self._ensure_assignment_matches(task, payload.assignment_id)
                recorded_execution_id = task.metadata.get("runner_execution_id")
                if recorded_execution_id is not None and payload.runner_execution_id != recorded_execution_id:
                    raise PermissionError("Runner execution ID no longer matches the assigned operation.")
                recorded_receipt = task.metadata.get("report_receipt_sha256")
                if (task.status != "assigned" and receipt and isinstance(recorded_receipt, str)
                        and recorded_receipt in runner_report_encodings(payload)):
                    logger.info("compatibility_task_report_receipt_reused", extra={
                        "task_id": task_id, "runner_id": runner_id, "task_status": task.status,
                    })
                    return task
                self._ensure_task_can_be_reported(task)
            except (PermissionError, CompatibilityRunnerNotFound) as exc:
                observation = self._append_report_observation_locked(task, runner_id, payload, now=now)
                if observation is None:
                    raise
                missing_runner = isinstance(exc, CompatibilityRunnerNotFound)
                raise CompatibilityRunnerReportObserved(
                    "Runner not found" if missing_runner else str(exc), observation,
                    status_code=404 if missing_runner else 409,
                ) from None
            raw_artifacts = payload.artifacts
            if not raw_artifacts and isinstance(payload.result.get("artifacts"), list):
                raw_artifacts = payload.result.get("artifacts") or []
            artifacts: list[CompatibilityArtifactRecord] = []
            reserved_artifact_ids = {artifact.artifact_id for artifact in task.artifacts}
            for item in raw_artifacts:
                if not isinstance(item, dict):
                    continue
                artifact = self._normalize_artifact(
                    item,
                    task=task,
                    runner_id=runner_id,
                    created_at=now,
                    reserved_artifact_ids=reserved_artifact_ids,
                )
                artifacts.append(artifact)
                reserved_artifact_ids.add(artifact.artifact_id)
            merged_artifacts = [*task.artifacts, *artifacts]
            result = runner_report_result(payload, merged_artifacts)
            ignored_source_keys = RUNNER_DISPATCH_METADATA_KEYS.intersection(payload.metadata)
            if ignored_source_keys:
                logger.warning("compatibility_report_dispatch_metadata_ignored", extra={
                    "task_id": task_id, "runner_id": runner_id,
                    "ignored_key_count": len(ignored_source_keys), "reason_code": "dispatch_metadata_owned",
                })
            updated_metadata = {
                **runner_task_report_metadata(task.metadata, payload.metadata),
                "report_receipt_sha256": receipt,
            }
            if payload.runner_execution_id is not None:
                updated_metadata["runner_execution_id"] = payload.runner_execution_id
            updated = task.model_copy(
                update={
                    "status": status,
                    "result": result,
                    "artifacts": merged_artifacts,
                    "error": payload.error,
                    "updated_at": now,
                    "metadata": updated_metadata,
                }
            )
            self._tasks[task_id] = updated
            for artifact in artifacts:
                self._artifacts[artifact.artifact_id] = artifact
            runner = self._runners.get(runner_id)
            if runner is not None:
                runner = runner.model_copy(
                    update={
                        "active_task_ids": [item for item in runner.active_task_ids if item != task_id],
                        "heartbeat_at": now,
                    }
                )
                self._runners[runner_id] = runner
            self._save_state()
            return updated

    @staticmethod
    def _report_observation_artifact_id(task_id: str, runner_id: str, assignment_id: str, receipt: str) -> str:
        identity = json.dumps([task_id, runner_id, assignment_id, receipt], ensure_ascii=False, separators=(",", ":"))
        return _REPORT_OBSERVATION_ID_PREFIX + sha256(identity.encode("utf-8")).hexdigest()

    def _append_report_observation_locked(
        self, task: CompatibilityQueuedTask, runner_id: str, payload: CompatibilityRunnerTaskReportRequest,
        *, now: str,
    ) -> CompatibilityRunnerReportObservation | None:
        assignment_id = payload.assignment_id
        receipt = runner_report_receipt(payload)
        if not assignment_id or not receipt:
            return None
        artifact_id = self._report_observation_artifact_id(task.task_id, runner_id, assignment_id, receipt)
        existing = None
        for digest in runner_report_encodings(payload):
            candidate_id = self._report_observation_artifact_id(task.task_id, runner_id, assignment_id, digest)
            if candidate_id in self._artifacts:
                artifact_id, receipt, existing = candidate_id, digest, self._artifacts[candidate_id]
                break
        if existing is not None:
            observation = self._checked_report_observation(existing)
            if (observation.task_id, observation.runner_id, observation.assignment_id, observation.report_receipt_sha256) != (
                task.task_id, runner_id, assignment_id, receipt,
            ):
                logger.error("compatibility_runner_report_observation_identity_conflict", extra={
                    "task_id": task.task_id, "runner_id": runner_id, "artifact_id": artifact_id,
                })
                raise CompatibilityRunnerStateError("Runner report observation identity conflicts with the report.")
            event = "compatibility_runner_report_observation_reused"
        else:
            history = task.metadata.get("retry_history")
            recorded = (
                task.assigned_runner_id == runner_id and task.metadata.get("assignment_id") == assignment_id
            ) or (
                isinstance(history, list) and any(
                    isinstance(item, dict) and item.get("previous_runner_id") == runner_id
                    and item.get("previous_assignment_id") == assignment_id for item in history
                )
            )
            if not recorded:
                return None
            # Like PostgresToolJobStore.append_framework_late_output: bind the
            # original attempt and content, without publishing a task result.
            observation = CompatibilityRunnerReportObservation(
                artifact_id=artifact_id, task_id=task.task_id, dispatch_id=task.dispatch_id,
                plan_id=task.plan_id, environment_id=task.environment_id, runner_id=runner_id,
                assignment_id=assignment_id, runner_execution_id=payload.runner_execution_id,
                report_receipt_sha256=receipt, observed_at=now,
            )
            artifact = self._inline_observation_artifact(
                observation, artifact_type="runner_late_report", marker="runner_report_observation",
                label="迟到 Runner 报告（非权威，待核查）", content=runner_report_content(payload),
            )
            self._checked_report_observation(artifact)
            self._artifacts[artifact_id] = artifact
            self._save_state()
            event = "compatibility_runner_report_observation_committed"
        logger.info(event, extra={
            "task_id": task.task_id, "runner_id": runner_id, "assignment_id": assignment_id,
            "artifact_id": artifact_id, "task_status": task.status,
            "recovery_reason": task.metadata.get("recovery_reason"),
        })
        return observation

    def _checked_report_observation(self, artifact: CompatibilityArtifactRecord) -> CompatibilityRunnerReportObservation:
        try:
            raw = artifact.metadata["runner_report_observation"]
            observation = CompatibilityRunnerReportObservation.model_validate(raw)
            content = self._inline_observation_content(artifact, observation, artifact_type="runner_late_report")
            payload = CompatibilityRunnerTaskReportRequest.model_validate_json(content, strict=True)
            expected_observation = observation.model_dump(mode="json")
            if (
                (raw != expected_observation
                    and raw != observation.model_dump(mode="json", exclude_none=True))
                or payload.assignment_id != observation.assignment_id
                or payload.runner_execution_id != observation.runner_execution_id
                or runner_report_encodings(payload).get(observation.report_receipt_sha256) != content
                or observation.artifact_id != self._report_observation_artifact_id(
                    observation.task_id, observation.runner_id, observation.assignment_id, observation.report_receipt_sha256,
                )
            ):
                raise ValueError("Observation differs from its original reference or content.")
            return observation
        except (KeyError, ValueError, TypeError) as exc:
            logger.error("compatibility_runner_report_observation_invalid", extra={
                "artifact_id": artifact.artifact_id, "task_id": artifact.task_id, "error_type": type(exc).__name__,
            })
            raise CompatibilityRunnerStateError("Runner report observation is invalid.") from None

    def _inline_observation_artifact(
        self, observation: CompatibilityRunnerReportObservation | CompatibilityModeExecutionObservation,
        *, artifact_type: str, marker: str, label: str, content: str,
    ) -> CompatibilityArtifactRecord:
        return CompatibilityArtifactRecord(
            **{field: getattr(observation, field) for field in (
                "artifact_id", "task_id", "dispatch_id", "plan_id", "environment_id", "runner_id",
            )},
            type=artifact_type, uri=f"/api/v1/compatibility/artifacts/{observation.artifact_id}/content",
            mime_type="application/json", label=label, created_at=observation.observed_at,
            metadata={"storage_backend": "inline_text", marker: observation.model_dump(mode="json"),
                "__content_text": content},
        )

    def _inline_observation_content(
        self, artifact: CompatibilityArtifactRecord,
        observation: CompatibilityRunnerReportObservation | CompatibilityModeExecutionObservation,
        *, artifact_type: str,
    ) -> str:
        task = self._tasks.get(observation.task_id)
        content = artifact.metadata["__content_text"]
        if (not isinstance(content, str) or artifact.type != artifact_type or artifact.mime_type != "application/json"
            or artifact.metadata.get("storage_backend") != "inline_text" or artifact.created_at != observation.observed_at
            or artifact.uri != f"/api/v1/compatibility/artifacts/{observation.artifact_id}/content"
            or any(getattr(artifact, field) != getattr(observation, field) for field in (
                "artifact_id", "task_id", "dispatch_id", "plan_id", "environment_id", "runner_id",
            ))
            or task is None or any(getattr(task, field) != getattr(observation, field) for field in (
                "task_id", "dispatch_id", "plan_id", "environment_id",
            ))):
            raise ValueError("Observation differs from its original artifact or task reference.")
        return content

    async def upload_task_artifact(
        self,
        runner_id: str,
        task_id: str,
        payload: CompatibilityArtifactUploadRequest,
    ) -> CompatibilityArtifactRecord:
        now = _utc_now()
        if payload.upload_id and not payload.assignment_id:
            raise ValueError("Idempotent artifact upload requires assignment_id.")
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            self._ensure_runner_can_write_task(runner_id, task)
            self._ensure_assignment_matches(task, payload.assignment_id)
            content = self._decode_base64(payload.content_base64)
            receipt_payload = payload.model_dump(mode="json", exclude={"content_base64"})
            receipt_payload["content_sha256"] = sha256(content).hexdigest()
            receipt = sha256(json.dumps(receipt_payload, ensure_ascii=False, sort_keys=True,
                                        allow_nan=False).encode("utf-8")).hexdigest()
            existing = self._artifact_upload_receipt(task, payload, receipt)
            if existing is not None:
                return existing
            task_snapshot = task

        artifact_id = new_id("artifact")
        uri, metadata = await self._store_uploaded_artifact(
            artifact_id=artifact_id,
            task=task_snapshot,
            payload=payload,
            content=content,
        )

        try:
            async with self._lock:
                task = self._tasks.get(task_id)
                if task is None:
                    raise KeyError(task_id)
                self._ensure_runner_can_write_task(runner_id, task)
                self._ensure_assignment_matches(task, task_snapshot.metadata.get("assignment_id"), strict=True)
                existing = self._artifact_upload_receipt(task, payload, receipt)
                if existing is None:
                    artifact = CompatibilityArtifactRecord(
                        artifact_id=artifact_id,
                        task_id=task.task_id,
                        dispatch_id=task.dispatch_id,
                        plan_id=task.plan_id,
                        runner_id=runner_id,
                        environment_id=task.environment_id,
                        type=payload.type or "evidence",
                        uri=uri,
                        mime_type=payload.mime_type or self._content_type(payload.filename),
                        label=payload.label or payload.filename or payload.type or "artifact",
                        created_at=now,
                        metadata={
                            **self._reported_artifact_metadata(payload.metadata),
                            **metadata,
                            "case_ids": task.case_ids,
                            "original_filename": payload.filename,
                            "size_bytes": len(content),
                            "upload_id": payload.upload_id,
                            "upload_assignment_id": payload.assignment_id,
                            "upload_receipt_sha256": receipt if payload.upload_id else None,
                        },
                    )
                    self._artifacts[artifact.artifact_id] = artifact
                    updated = task.model_copy(
                        update={
                            "artifacts": [*task.artifacts, artifact],
                            "updated_at": now,
                        }
                    )
                    self._tasks[task_id] = updated
                    self._save_state()
                    logger.info("compatibility_artifact_upload_committed", extra={
                        "task_id": task_id, "artifact_id": artifact_id, "idempotent": bool(payload.upload_id),
                    })
                    return artifact
            # The winner is already indexed. Only this request's distinct
            # storage object is compensated, outside the service state lock.
            await self._delete_stored_artifact(uri, metadata)
            return existing
        except Exception:
            await self._delete_stored_artifact(uri, metadata)
            raise

    def _artifact_upload_receipt(
        self, task: CompatibilityQueuedTask, payload: CompatibilityArtifactUploadRequest, receipt: str,
    ) -> CompatibilityArtifactRecord | None:
        if not payload.upload_id:
            return None
        for artifact in task.artifacts:
            if (artifact.metadata.get("upload_id") == payload.upload_id
                    and artifact.metadata.get("upload_assignment_id") == payload.assignment_id):
                if artifact.metadata.get("upload_receipt_sha256") != receipt:
                    raise PermissionError("Artifact upload identity was reused with different content.")
                logger.info("compatibility_artifact_upload_reused", extra={"task_id": task.task_id})
                return artifact
        return None

    async def list_tasks(self, *, dispatch_id: str | None = None, runner_id: str | None = None) -> list[CompatibilityQueuedTask]:
        async with self._lock:
            self._hold_stale_assigned_tasks_locked()
            tasks = list(self._tasks.values())
            if dispatch_id:
                tasks = [task for task in tasks if task.dispatch_id == dispatch_id]
            if runner_id:
                tasks = [task for task in tasks if task.assigned_runner_id == runner_id]
            return sorted(tasks, key=lambda item: item.updated_at, reverse=True)

    async def read_task_snapshot(self, task_id: str) -> CompatibilityQueuedTask:
        """Read committed task state without heartbeat recovery or reassignment.

        Unlike list_tasks, this diagnostic port must not reap expired Runner
        assignments.  Return a detached value so readers cannot mutate the
        authoritative catalog through aliases.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            logger.info("compatibility_task_snapshot_read", extra={"task_id": task_id, "task_status": task.status})
            return task.model_copy(deep=True)

    async def read_dispatch_snapshot(self, dispatch_id: str) -> list[CompatibilityQueuedTask]:
        """Atomic detached observation, with the same no-reaping rule as task snapshots."""
        async with self._lock:
            tasks = [task for task in self._tasks.values() if task.dispatch_id == dispatch_id]
            logger.info("compatibility_dispatch_snapshot_read", extra={
                "dispatch_id": dispatch_id, "task_count": len(tasks),
            })
            return deepcopy(sorted(tasks, key=lambda task: (task.created_at, task.task_id)))

    async def read_dispatch_evidence_snapshot(self, dispatch_id: str):
        """Atomic evidence read, including terminal tasks, with no delivery authority."""
        async with self._lock:
            tasks = sorted((task for task in self._tasks.values() if task.dispatch_id == dispatch_id),
                key=lambda task: (task.created_at, task.task_id))
            evidence = {}
            for task in tasks:
                if task.metadata.get("mode_calls_execution_result_artifact_id") is not None:
                    observation, original = self._bound_mode_evidence(task)
                    evidence[task.task_id] = (observation, original)
            logger.info("compatibility_dispatch_evidence_snapshot_read", extra={
                "dispatch_id": dispatch_id, "task_count": len(tasks), "bound_result_count": len(evidence),
            })
            return deepcopy((tasks, evidence))

    async def get_assigned_task_for_runner(self, runner_id: str, task_id: str) -> CompatibilityQueuedTask:
        async with self._lock:
            self._hold_stale_assigned_tasks_locked()
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            self._ensure_runner_can_write_task(runner_id, task)
            return task

    async def begin_mode_call_execution(
        self, runner_id: str, task_id: str, *, assignment_id: str | None = None,
    ) -> CompatibilityQueuedTask:
        now = _utc_now()
        async with self._lock:
            self._hold_stale_assigned_tasks_locked(now)
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            self._ensure_runner_can_write_task(runner_id, task)
            self._ensure_assignment_matches(task, assignment_id)
            self._ensure_task_can_be_reported(task)
            execution_status = str(task.metadata.get("mode_calls_execution_status") or "").strip().lower()
            if execution_status in {"running", "completed", "failed", "partial"}:
                raise PermissionError(f"Mode calls for task {task_id} have already been executed or are running.")
            reference = CompatibilityModeExecutionReference(
                task_id=task.task_id, dispatch_id=task.dispatch_id, plan_id=task.plan_id,
                environment_id=task.environment_id, runner_id=runner_id,
                assignment_id=task.metadata["assignment_id"], execution_id=new_id("mode_execution"),
                definition_sha256=runner_mode_definition_sha256(runner_mode_definition(task)),
            )
            updated = task.model_copy(
                update={
                    "updated_at": now,
                    "metadata": {
                        **self._clear_mode_call_execution_metadata(task.metadata),
                        "mode_calls_execution_status": "running",
                        "mode_calls_execution_started_at": now,
                        "mode_calls_execution_runner_id": runner_id,
                        "mode_calls_execution_id": reference.execution_id,
                        "mode_calls_execution_reference": reference.model_dump(mode="json"),
                    },
                }
            )
            self._tasks[task_id] = updated
            self._save_state()
            logger.info("compatibility_mode_execution_started", extra={"task_id": task_id, "runner_id": runner_id,
                "assignment_id": reference.assignment_id, "execution_id": reference.execution_id})
            return updated.model_copy(deep=True)

    def _mode_execution_reference(self, task: CompatibilityQueuedTask) -> CompatibilityModeExecutionReference:
        try:
            return CompatibilityModeExecutionReference.model_validate(task.metadata["mode_calls_execution_reference"])
        except (KeyError, ValueError, TypeError) as exc:
            logger.error("compatibility_mode_execution_reference_invalid", extra={
                "task_id": task.task_id, "error_type": type(exc).__name__,
            })
            raise CompatibilityRunnerStateError("Mode execution reference is invalid.") from None

    def _assert_mode_execution_locked(self, reference: CompatibilityModeExecutionReference) -> CompatibilityQueuedTask:
        task = self._tasks.get(reference.task_id)
        if task is None:
            raise CompatibilityModeExecutionAuthorityLost("Task not found", status_code=404)
        try:
            self._ensure_runner_can_write_task(reference.runner_id, task)
            self._ensure_assignment_matches(task, reference.assignment_id, strict=True)
            self._ensure_task_can_be_reported(task)
        except CompatibilityRunnerNotFound:
            raise CompatibilityModeExecutionAuthorityLost("Runner not found", status_code=404) from None
        except PermissionError:
            raise CompatibilityModeExecutionAuthorityLost("Mode execution no longer owns the assigned task.") from None
        if (self._is_runner_stale(self._runners[reference.runner_id])
            or task.metadata.get("mode_calls_execution_status") != "running"
            or task.metadata.get("mode_calls_execution_id") != reference.execution_id
            or task.metadata.get("mode_calls_execution_reference") != reference.model_dump(mode="json")
            or any(getattr(task, field) != getattr(reference, field) for field in (
                "task_id", "dispatch_id", "plan_id", "environment_id",
            ))
            or runner_mode_definition_sha256(runner_mode_definition(task)) != reference.definition_sha256):
            raise CompatibilityModeExecutionAuthorityLost("Mode execution identity, definition or Runner lease changed.")
        return task

    async def assert_mode_call_execution(
        self, reference: CompatibilityModeExecutionReference, *, call_index: int | None = None,
        call: ModelToolCall | None = None,
    ) -> None:
        async with self._lock:
            try:
                task = self._assert_mode_execution_locked(reference)
                if call is not None:
                    if type(call_index) is not int or not 0 <= call_index < len(task.mode_calls):
                        raise CompatibilityModeExecutionAuthorityLost("Mode call position differs from its frozen execution.")
                    expected = task.mode_calls[call_index]
                    expected_arguments = {key: value for key, value in expected.get("arguments", {}).items()
                        if not is_reserved_tool_argument(key)}
                    # Python equality conflates JSON false/0/0.0; freeze the
                    # actual wire representation with the definition's canonical rules.
                    if (call.id != f"{reference.task_id}-{reference.execution_id}-mode-call-{call_index + 1}"
                        or call.name != str(expected.get("tool_key") or "").strip()
                        or runner_mode_definition_sha256({"arguments": call.arguments})
                            != runner_mode_definition_sha256({"arguments": expected_arguments})):
                        raise CompatibilityModeExecutionAuthorityLost("Mode call differs from its frozen execution.")
            except CompatibilityModeExecutionAuthorityLost as exc:
                logger.warning("compatibility_mode_execution_authority_lost", extra={"task_id": reference.task_id,
                    "runner_id": reference.runner_id, "assignment_id": reference.assignment_id,
                    "execution_id": reference.execution_id, "error_type": type(exc).__name__})
                raise

    def _stage_mode_call_finish(self, task: CompatibilityQueuedTask, *, status: str, result_count: int,
                                now: str, result_artifact_id: str | None = None) -> CompatibilityQueuedTask:
        updated = task.model_copy(update={"updated_at": now, "metadata": {
            **task.metadata, "mode_calls_execution_status": status,
            "mode_calls_execution_completed_at": now, "mode_calls_execution_result_count": result_count,
            "mode_calls_execution_result_artifact_id": result_artifact_id,
        }})
        self._tasks[task.task_id] = updated
        return updated

    async def finish_mode_call_execution(
        self,
        runner_id: str,
        task_id: str,
        *,
        status: str,
        result_count: int,
        assignment_id: str | None = None,
        execution_id: str | None = None,
    ) -> CompatibilityQueuedTask:
        now = _utc_now()
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)
            self._ensure_runner_can_write_task(runner_id, task)
            self._ensure_assignment_matches(task, assignment_id)
            reference = self._mode_execution_reference(task)
            if execution_id != reference.execution_id:
                raise CompatibilityModeExecutionAuthorityLost("Mode execution ID no longer matches this request.")
            self._assert_mode_execution_locked(reference)
            updated = self._stage_mode_call_finish(task, status=status, result_count=result_count, now=now)
            self._save_state()
            return updated.model_copy(deep=True)

    async def complete_mode_call_execution(
        self, original: CompatibilityQueuedTask, response: dict[str, Any], *, error_type: str | None = None,
        authority_error: CompatibilityModeExecutionAuthorityLost | None = None,
    ) -> dict[str, Any]:
        """Commit bridge evidence independently; only the current execution can settle its metadata."""
        reference = self._mode_execution_reference(original)
        now = _utc_now()
        async with self._lock:
            lost = authority_error
            try:
                current = self._assert_mode_execution_locked(reference)
            except CompatibilityModeExecutionAuthorityLost as exc:
                lost = lost or exc
            response = deepcopy(response)
            if lost is not None:
                response.update(ok=False, status="failed",
                    summary="Mode execution lost its original authority; returned results are observation only.")
            evidence = CompatibilityModeExecutionEvidence(reference=reference, **runner_mode_definition(original),
                response=response, error_type=error_type)
            content = runner_mode_evidence_content(evidence)
            digest = sha256(content.encode("utf-8")).hexdigest()
            artifact_id = runner_mode_observation_artifact_id(reference, digest)
            existing = self._artifacts.get(artifact_id)
            if existing is not None:
                observation = self._checked_mode_observation(existing)
                if existing.metadata["__content_text"] != content:
                    raise CompatibilityRunnerStateError("Mode execution observation content conflicts with its identity.")
            else:
                task = self._tasks.get(reference.task_id)
                history = task.metadata.get("retry_history") if task else None
                references = [task.metadata.get("mode_calls_execution_reference")] if task else []
                references.extend(item.get("previous_mode_call_execution", {}).get("mode_calls_execution_reference")
                    for item in (history if isinstance(history, list) else [])
                    if isinstance(item, dict) and isinstance(item.get("previous_mode_call_execution"), dict))
                if reference.model_dump(mode="json") not in references:
                    raise CompatibilityRunnerStateError("Mode execution has no recorded original reference.")
                observation = CompatibilityModeExecutionObservation(**reference.model_dump(mode="json"),
                    artifact_id=artifact_id, content_sha256=digest, observed_at=now)
                artifact = self._inline_observation_artifact(observation, artifact_type="runner_mode_execution",
                    marker="runner_mode_execution_observation", label="模式桥执行结果（非权威，待核查）", content=content)
                self._checked_mode_observation(artifact)
                self._artifacts[artifact_id] = artifact
            if lost is None:
                self._stage_mode_call_finish(current, status=response["status"],
                    result_count=len(response["mode_call_results"]), now=now, result_artifact_id=artifact_id)
            if existing is None or lost is None:
                self._save_state()
            logger.info("compatibility_mode_execution_observed", extra={"task_id": reference.task_id,
                "runner_id": reference.runner_id, "assignment_id": reference.assignment_id,
                "execution_id": reference.execution_id, "artifact_id": artifact_id,
                "task_status": self._tasks[reference.task_id].status, "error_type": error_type})
            if lost is not None:
                raise CompatibilityModeExecutionAuthorityLost(str(lost), status_code=lost.status_code,
                    observation=observation)
            return response

    def _checked_mode_observation(self, artifact: CompatibilityArtifactRecord) -> CompatibilityModeExecutionObservation:
        try:
            raw = artifact.metadata["runner_mode_execution_observation"]
            observation = CompatibilityModeExecutionObservation.model_validate(raw)
            content = self._inline_observation_content(artifact, observation, artifact_type="runner_mode_execution")
            evidence = CompatibilityModeExecutionEvidence.model_validate_json(content)
            validate_runner_mode_evidence(observation, evidence)
            if (raw != observation.model_dump(mode="json")
                or content != runner_mode_evidence_content(evidence)):
                raise ValueError("Mode observation differs from its original definition or content.")
            return observation
        except (KeyError, ValueError, TypeError) as exc:
            logger.error("compatibility_mode_execution_observation_invalid", extra={"task_id": artifact.task_id,
                "artifact_id": artifact.artifact_id, "error_type": type(exc).__name__})
            raise CompatibilityRunnerStateError("Mode execution observation is invalid.") from None

    def _bound_mode_evidence(self, task: CompatibilityQueuedTask):
        """One finish-binding verifier for live delivery and read-only evidence."""
        try:
            reference = self._mode_execution_reference(task)
            status = task.metadata.get("mode_calls_execution_status")
            if (status not in {"completed", "failed", "partial"}
                or reference.runner_id != task.assigned_runner_id
                or reference.assignment_id != task.metadata.get("assignment_id")
                or any(getattr(task, field) != getattr(reference, field)
                    for field in ("task_id", "dispatch_id", "plan_id", "environment_id"))
                or task.metadata.get("mode_calls_execution_runner_id") != reference.runner_id
                or task.metadata.get("mode_calls_execution_id") != reference.execution_id
                or runner_mode_definition_sha256(runner_mode_definition(task)) != reference.definition_sha256):
                raise ValueError("Mode finish differs from its frozen execution.")
            artifact = self._artifacts[task.metadata["mode_calls_execution_result_artifact_id"]]
            observation = self._checked_mode_observation(artifact)
            evidence = CompatibilityModeExecutionEvidence.model_validate_json(artifact.metadata["__content_text"])
            count = task.metadata.get("mode_calls_execution_result_count")
            if (evidence.reference != reference or status != evidence.response.get("status")
                or task.metadata.get("mode_calls_execution_completed_at") != observation.observed_at
                or type(count) is not int or count != len(evidence.response["mode_call_results"])):
                raise ValueError("Mode finish differs from its bound result.")
            validate_runner_mode_response(evidence.response, task_id=task.task_id, runner_id=reference.runner_id,
                mode_calls=evidence.mode_calls, error_type=evidence.error_type)
            return observation, evidence
        except (KeyError, ValueError, TypeError) as exc:
            logger.error("compatibility_mode_execution_query_invalid", extra={"task_id": task.task_id,
                "runner_id": task.assigned_runner_id, "assignment_id": task.metadata.get("assignment_id"),
                "error_type": type(exc).__name__})
            raise CompatibilityRunnerStateError("Mode execution query evidence is invalid.") from None

    async def query_mode_call_execution(
        self, runner_id: str, task_id: str, *, assignment_id: str,
    ) -> CompatibilityModeExecutionQuery:
        """Read a current, atomically bound finish only; never reap or dispatch.

        Reuse the original observation verifier, not a scan for plausible output.
        Legacy finishes without the binding remain unknown. A late observation
        cannot acquire this binding and cannot be promoted by this read port.
        """
        async with self._lock:
            task = self._tasks.get(task_id)
            if task is None:
                raise KeyError(task_id)

            def classified(status, reason_code, **evidence):
                result = CompatibilityModeExecutionQuery(runner_id=runner_id, task_id=task_id,
                    assignment_id=assignment_id, status=status, reason_code=reason_code, **evidence)
                logger.info("compatibility_mode_execution_queried", extra={"task_id": task_id,
                    "runner_id": runner_id, "assignment_id": assignment_id, "status": status,
                    "recovery_reason": reason_code})
                return result.model_copy(deep=True)

            if task.assigned_runner_id != runner_id or task.metadata.get("assignment_id") != assignment_id:
                return classified("conflict", "assignment_superseded")
            if task.status != "assigned":
                return classified("conflict", "task_not_assigned")
            runner = self._runners.get(runner_id)
            if runner is None:
                return classified("conflict", "runner_unavailable")
            if self._is_runner_stale(runner):
                return classified("conflict", "runner_lease_expired")
            status = task.metadata.get("mode_calls_execution_status")
            if status is None:
                return classified("unknown", "execution_not_started")
            if status == "running":
                return classified("unknown", "execution_running")
            artifact_id = task.metadata.get("mode_calls_execution_result_artifact_id")
            if artifact_id is None:
                return classified("unknown", "execution_result_unbound")
            observation, evidence = self._bound_mode_evidence(task)
            return classified("available", "result_available", observation=observation, evidence=evidence)

    async def requeue_tasks(self, payload: CompatibilityTaskRequeueRequest) -> CompatibilityTaskRequeueResponse:
        now = _utc_now()
        wanted_task_ids = set(payload.task_ids)
        wanted_statuses = set(self._normalize_list(payload.statuses or ["failed"]))
        requeued: list[str] = []
        skipped_reasons: dict[str, str] = {}
        async with self._lock:
            for task_id, task in list(self._tasks.items()):
                if wanted_task_ids and task_id not in wanted_task_ids:
                    continue
                if payload.dispatch_id and task.dispatch_id != payload.dispatch_id:
                    if wanted_task_ids:
                        skipped_reasons[task_id] = "dispatch_filter_mismatch"
                    continue
                if payload.runner_id and task.assigned_runner_id != payload.runner_id:
                    if wanted_task_ids:
                        skipped_reasons[task_id] = "runner_filter_mismatch"
                    continue
                if wanted_statuses and str(task.status).lower() not in wanted_statuses:
                    if wanted_task_ids:
                        skipped_reasons[task_id] = f"status_{task.status}_not_requeueable"
                    continue
                self._stage_requeued_task(task, now=now, reason=payload.reason)
                requeued.append(task_id)
            if requeued:
                for runner_id, runner in list(self._runners.items()):
                    active = [item for item in runner.active_task_ids if item not in requeued]
                    if active != runner.active_task_ids:
                        self._runners[runner_id] = runner.model_copy(update={"active_task_ids": active})
                self._save_state()
        for task_id in sorted(wanted_task_ids - set(requeued) - set(skipped_reasons)):
            skipped_reasons[task_id] = "task_not_found"
        return CompatibilityTaskRequeueResponse(
            requeued_count=len(requeued),
            task_ids=requeued,
            skipped_task_ids=sorted(skipped_reasons),
            skipped_reasons=skipped_reasons,
        )

    async def list_artifacts(
        self,
        *,
        task_id: str | None = None,
        dispatch_id: str | None = None,
        runner_id: str | None = None,
        artifact_type: str | None = None,
    ) -> list[CompatibilityArtifactRecord]:
        async with self._lock:
            artifacts = list(self._artifacts.values())
            if task_id:
                artifacts = [artifact for artifact in artifacts if artifact.task_id == task_id]
            if dispatch_id:
                artifacts = [artifact for artifact in artifacts if artifact.dispatch_id == dispatch_id]
            if runner_id:
                artifacts = [artifact for artifact in artifacts if artifact.runner_id == runner_id]
            if artifact_type:
                artifacts = [artifact for artifact in artifacts if artifact.type == artifact_type]
            return sorted(artifacts, key=lambda item: item.created_at, reverse=True)

    async def read_artifact_content(self, artifact_id: str) -> dict[str, Any]:
        async with self._lock:
            artifact = self._artifacts.get(artifact_id)
        if artifact is None:
            raise KeyError(artifact_id)
        if artifact_id.startswith(RUNNER_MODE_OBSERVATION_ID_PREFIX) or "runner_mode_execution_observation" in artifact.metadata:
            self._checked_mode_observation(artifact)
            return {"content": artifact.metadata["__content_text"].encode("utf-8"),
                "content_type": "application/json", "filename": "runner-mode-execution.json"}
        if artifact_id.startswith(_REPORT_OBSERVATION_ID_PREFIX) or "runner_report_observation" in artifact.metadata:
            self._checked_report_observation(artifact)
            return {
                "content": artifact.metadata["__content_text"].encode("utf-8"),
                "content_type": "application/json",
                "filename": "runner-late-report.json",
            }
        if artifact.uri.startswith("rustfs://") and self._artifact_storage_service is not None:
            stored = await self._artifact_storage_service.read_object_uri(artifact.uri)
            return {
                "content": stored["content"],
                "content_type": stored.get("content_type") or artifact.mime_type or "application/octet-stream",
                "filename": artifact.metadata.get("original_filename") or artifact.label or artifact.artifact_id,
            }
        local_path = str(artifact.metadata.get("local_path") or "").strip()
        if local_path:
            path = Path(local_path).resolve()
            root = self._local_artifact_root.resolve()
            if path == root or root in path.parents:
                if not path.exists() or not path.is_file():
                    raise CompatibilityArtifactContentUnavailable(f"Artifact file is missing: {artifact_id}.")
                return {
                    "path": path,
                    "content_type": artifact.mime_type or self._content_type(path.name),
                    "filename": artifact.metadata.get("original_filename") or path.name,
                }
        raise CompatibilityArtifactContentUnavailable(f"Artifact content is not available for {artifact_id}.")

    async def summarize_tasks(
        self,
        *,
        dispatch_id: str | None = None,
        runner_id: str | None = None,
    ) -> CompatibilityRunnerTaskSummary:
        tasks = await self.list_tasks(dispatch_id=dispatch_id, runner_id=runner_id)
        summary = CompatibilityRunnerTaskSummary(total=len(tasks))
        for task in tasks:
            status = str(task.status or "other").lower()
            if status in {"queued", "assigned", "completed", "failed", "cancelled"}:
                setattr(summary, status, getattr(summary, status) + 1)
            else:
                summary.other += 1
            summary.artifact_count += len(task.artifacts)
            env_summary = summary.by_environment.setdefault(
                task.environment_id,
                {
                    "total": 0,
                    "queued": 0,
                    "assigned": 0,
                    "completed": 0,
                    "failed": 0,
                    "cancelled": 0,
                    "other": 0,
                    "artifact_count": 0,
                },
            )
            env_summary["total"] += 1
            env_summary[status if status in env_summary else "other"] += 1
            env_summary["artifact_count"] += len(task.artifacts)
            if status == "failed":
                summary.failure_summaries.append(
                    {
                        "task_id": task.task_id,
                        "environment_id": task.environment_id,
                        "runner_id": task.assigned_runner_id,
                        "summary": task.result.get("summary") or task.error or "Runner task failed.",
                        "error": task.error,
                        "artifact_count": len(task.artifacts),
                    }
                )
        return summary

    async def build_report(
        self,
        *,
        dispatch_id: str | None = None,
        runner_id: str | None = None,
    ) -> CompatibilityExecutionReport:
        tasks = await self.list_tasks(dispatch_id=dispatch_id, runner_id=runner_id)
        artifacts = self._current_task_artifacts(tasks)
        completed = sum(1 for task in tasks if task.status == "completed")
        failed = sum(1 for task in tasks if task.status == "failed")
        cancelled = sum(1 for task in tasks if task.status == "cancelled")
        pending = sum(1 for task in tasks if task.status not in {"completed", "failed", "cancelled"})
        total = len(tasks)
        completion_rate = round((completed / total) * 100, 2) if total else 0
        environment_reports = self._environment_reports(tasks)
        failures = [
            CompatibilityFailureReport(
                task_id=task.task_id,
                environment_id=task.environment_id,
                runner_id=task.assigned_runner_id,
                summary=str(task.result.get("summary") or task.error or "Runner task failed."),
                error=task.error,
                artifact_ids=[artifact.artifact_id for artifact in task.artifacts],
            )
            for task in tasks
            if task.status == "failed"
        ]
        recoverable_tasks = [
            CompatibilityRecoverableTaskReport(
                task_id=task.task_id,
                environment_id=task.environment_id,
                runner_id=task.assigned_runner_id,
                status=task.status,
                summary=self._recoverable_task_summary(task),
                error=task.error,
            )
            for task in tasks
            if self._is_recoverable_task(task)
        ]
        status = "empty"
        if total:
            if failed:
                status = "failed"
            elif pending:
                status = "recovery_required" if any(task.status == "recovery_required" for task in tasks) else "running"
            elif cancelled and completed:
                status = "partial"
            elif cancelled:
                status = "cancelled"
            else:
                status = "completed"
        summary = self._report_summary(
            total=total,
            completed=completed,
            failed=failed,
            cancelled=cancelled,
            pending=pending,
            completion_rate=completion_rate,
        )
        domain = CompatibilityResultAggregator.unassessed_matrix()
        report = CompatibilityExecutionReport(
            report_id=new_id("compat_report"),
            dispatch_id=dispatch_id,
            runner_id=runner_id,
            generated_at=_utc_now(),
            status=status,
            adjudication_status=domain["adjudication_status"],
            summary=summary,
            total_tasks=total,
            completed_tasks=completed,
            failed_tasks=failed,
            cancelled_tasks=cancelled,
            pending_tasks=pending,
            completion_rate=completion_rate,
            pass_rate=domain["pass_rate"],
            artifact_count=len(artifacts),
            environments=environment_reports,
            failures=failures,
            recoverable_tasks=recoverable_tasks,
            artifacts=artifacts[:50],
        )
        return report.model_copy(update={"markdown": self._report_markdown(report, tasks)})

    def _runner_matches_task(self, runner: CompatibilityRunnerRecord, task: CompatibilityQueuedTask) -> bool:
        return self._runner_matches_selector(runner, task.runner_selector or {})

    def _current_task_artifacts(self, tasks: list[CompatibilityQueuedTask]) -> list[CompatibilityArtifactRecord]:
        artifacts_by_id: dict[str, CompatibilityArtifactRecord] = {}
        for task in tasks:
            for artifact in task.artifacts:
                artifacts_by_id[artifact.artifact_id] = artifact
        return sorted(artifacts_by_id.values(), key=lambda item: item.created_at, reverse=True)

    def _runner_matches_selector(self, runner: CompatibilityRunnerRecord, selector: dict[str, Any]) -> bool:
        capabilities = set(self._normalize_list(runner.capabilities))
        required = set(self._normalize_list(selector.get("capabilities", [])))
        provider = str(selector.get("provider") or "").strip().lower()
        if provider:
            required.add(provider)
        browser = str(selector.get("browser") or "").strip().lower()
        if browser:
            required.add(browser)
        if required and not required.issubset(capabilities):
            return False
        os_name = str(selector.get("os") or "").strip().lower()
        runner_os = str(runner.os or "").strip().lower()
        if os_name and (not runner_os or os_name not in runner_os):
            return False
        os_version = str(selector.get("os_version") or "").strip().lower()
        if os_version:
            runner_os_version = str(runner.metadata.get("os_version") or "").strip().lower()
            if not self._version_matches(os_version, [runner_os, runner_os_version]):
                return False
        browser_version = str(selector.get("browser_version") or "").strip().lower()
        if browser_version and browser_version not in {"latest", "stable", "current"}:
            runner_browser_versions = self._runner_browser_versions(runner, browser)
            if not self._version_matches(browser_version, runner_browser_versions):
                return False
        device = str(selector.get("device") or "").strip().lower()
        if device:
            runner_devices = self._normalize_list(runner.devices)
            if not runner_devices or not any(device in item or item in device for item in runner_devices):
                return False
        return True

    def _runner_browser_versions(self, runner: CompatibilityRunnerRecord, browser: str) -> list[str]:
        values: list[Any] = []
        version = runner.metadata.get("browser_version")
        if version:
            values.append(version)
        versions = runner.metadata.get("browser_versions")
        if isinstance(versions, dict):
            if browser:
                values.extend(
                    self._metadata_values(
                        versions.get(browser) or versions.get(browser.lower()) or versions.get(browser.title())
                    )
                )
        elif versions:
            values.extend(self._metadata_values(versions))
        return self._normalize_list(values)

    def _metadata_values(self, value: Any) -> list[Any]:
        if value is None:
            return []
        if isinstance(value, list):
            return value
        return [value]

    def _version_matches(self, required: str, candidates: list[str]) -> bool:
        expected = str(required or "").strip().lower()
        if not expected:
            return True
        for raw_candidate in candidates:
            candidate = str(raw_candidate or "").strip().lower()
            if not candidate:
                continue
            if candidate == expected:
                return True
            if candidate.startswith(expected) and self._version_boundary(candidate, len(expected)):
                return True
            for token in self._version_tokens(candidate):
                if token == expected:
                    return True
                if token.startswith(expected) and self._version_boundary(token, len(expected)):
                    return True
        return False

    def _version_boundary(self, value: str, index: int) -> bool:
        return index >= len(value) or not value[index].isalnum()

    def _version_tokens(self, value: str) -> list[str]:
        tokens: list[str] = []
        current: list[str] = []
        for char in value:
            if char.isalnum() or char == ".":
                current.append(char)
            elif current:
                tokens.append("".join(current))
                current = []
        if current:
            tokens.append("".join(current))
        return tokens

    def _effective_runner_record(self, runner: CompatibilityRunnerRecord) -> CompatibilityRunnerRecord:
        if not self._is_runner_stale(runner):
            return runner
        return runner.model_copy(
            update={
                "status": "offline",
                "active_task_ids": [],
                "metadata": {
                    **runner.metadata,
                    "offline_reason": "heartbeat_timeout",
                    "heartbeat_timeout_seconds": self._runner_heartbeat_timeout_seconds(),
                },
            }
        )

    def _is_runner_stale(self, runner: CompatibilityRunnerRecord) -> bool:
        age_seconds = self._runner_heartbeat_age_seconds(runner)
        if age_seconds is None:
            return True
        return age_seconds > self._runner_heartbeat_timeout_seconds()

    def _runner_heartbeat_age_seconds(self, runner: CompatibilityRunnerRecord) -> float | None:
        heartbeat_at = self._parse_utc_timestamp(runner.heartbeat_at)
        if heartbeat_at is None:
            return None
        return (datetime.now(UTC).replace(tzinfo=None) - heartbeat_at).total_seconds()

    def _runner_heartbeat_timeout_seconds(self) -> int:
        return max(30, int(getattr(self._orchestration_settings, "compatibility_runner_heartbeat_timeout_seconds", 120) or 120))

    def _hold_stale_assigned_tasks_locked(self, now: str | None = None, *, persist: bool = True) -> list[str]:
        now = now or _utc_now()
        held: list[str] = []
        stale_runner_ids = {
            runner_id
            for runner_id, runner in self._runners.items()
            if self._is_runner_stale(runner)
        }
        for task_id, task in list(self._tasks.items()):
            if task.status != "assigned" or not task.assigned_runner_id:
                continue
            if task.assigned_runner_id not in stale_runner_ids and task.assigned_runner_id in self._runners:
                continue
            self._stage_interrupted_task_for_review(task, now=now, source="heartbeat")
            held.append(task_id)
        if held:
            for runner_id, runner in list(self._runners.items()):
                active = [item for item in runner.active_task_ids if item not in held]
                if active != runner.active_task_ids:
                    self._runners[runner_id] = runner.model_copy(update={"active_task_ids": active})
            if persist:
                self._save_state()
        return held

    def _stage_interrupted_task_for_review(
        self, task: CompatibilityQueuedTask, *, now: str, source: str,
    ) -> None:
        retry_limit = int(getattr(self._orchestration_settings, "compatibility_runner_max_automatic_retries", 3))
        # Dispatch may already have reached an external executor even without a
        # bridge-start marker. A retry budget cannot prove that nothing ran.
        self._tasks[task.task_id] = task.model_copy(update={
            "status": "recovery_required",
            "updated_at": now,
            "metadata": {
                **task.metadata,
                "automatic_retry_limit": retry_limit,
                "recovery_reason": "assignment_outcome_unknown",
                "recovery_required_at": now,
                "recovery_source": source,
            },
        })
        logger.warning("compatibility_task_recovery_required_staged", extra={
            "task_id": task.task_id, "runner_id": task.assigned_runner_id,
            "assignment_id": task.metadata.get("assignment_id"),
            "recovery_source": source, "recovery_reason": "assignment_outcome_unknown",
            "automatic_retry_count": task.metadata.get("automatic_retry_count", 0),
            "automatic_retry_limit": retry_limit,
        })

    def _stage_requeued_task(self, task: CompatibilityQueuedTask, *, now: str, reason: str) -> None:
        # Only an explicit manual requeue retires the current attempt. Preserve
        # the existing recent-ten history and queue-tail policy for this path.
        retry_history = deepcopy(list(task.metadata.get("retry_history") or []))
        retry_history.append({
            "at": now,
            "reason": reason,
            "source": "manual",
            "previous_status": task.status,
            "previous_runner_id": task.assigned_runner_id,
            "previous_assignment_id": task.metadata.get("assignment_id"),
            "previous_summary": task.result.get("summary") if isinstance(task.result, dict) else "",
            "previous_error": task.error,
            "previous_artifact_ids": [artifact.artifact_id for artifact in task.artifacts],
            "previous_result": deepcopy(task.result),
            "previous_artifacts": [artifact.model_dump(mode="json") for artifact in task.artifacts],
            "previous_mode_calls": deepcopy(task.mode_calls),
            "previous_mode_call_execution": deepcopy({
                key: value for key, value in task.metadata.items() if key.startswith("mode_calls_execution_")
            }),
        })
        retry_count = int(task.metadata.get("retry_count") or 0) + 1
        updated = task.model_copy(update={
            "status": "queued",
            "assigned_runner_id": None,
            "result": {},
            "artifacts": [],
            "error": None,
            "updated_at": now,
            "metadata": {
                **self._clear_mode_call_execution_metadata(task.metadata),
                "retry_count": retry_count,
                "automatic_retry_count": 0,
                "automatic_retry_limit": None,
                "recovery_reason": None,
                "recovery_required_at": None,
                "recovery_source": None,
                "assignment_id": None,
                "assignment_fencing_required": False,
                "report_receipt_sha256": None,
                "runner_execution_id": None,
                "retry_history": retry_history[-10:],
            },
        })
        # dict preserves insertion order; replacing a value keeps its old
        # position. Remove/reinsert so each retry joins the queue tail. The
        # existing state-file task list persists this order across reloads.
        self._tasks.pop(task.task_id)
        self._tasks[task.task_id] = updated
        logger.info("compatibility_task_requeue_staged", extra={
            "task_id": task.task_id, "requeue_source": "manual", "retry_count": retry_count,
            "previous_status": task.status, "previous_artifact_count": len(task.artifacts),
        })

    def _parse_utc_timestamp(self, value: str) -> datetime | None:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw.removesuffix("Z"))
        except ValueError:
            return None

    def _normalize_list(self, values: Any) -> list[str]:
        if not isinstance(values, list):
            values = [values] if values else []
        return [str(item).strip().lower() for item in values if str(item).strip()]

    def _clear_mode_call_execution_metadata(self, metadata: dict[str, Any]) -> dict[str, Any]:
        return {
            **metadata,
            "mode_calls_execution_status": None,
            "mode_calls_execution_started_at": None,
            "mode_calls_execution_completed_at": None,
            "mode_calls_execution_result_count": None,
            "mode_calls_execution_runner_id": None,
            "mode_calls_execution_id": None,
            "mode_calls_execution_reference": None,
            "mode_calls_execution_result_artifact_id": None,
        }

    def _unique_artifact_id(self, requested_id: str, reserved_artifact_ids: set[str]) -> str:
        artifact_id = str(requested_id or "").strip()
        if artifact_id and artifact_id not in self._artifacts and artifact_id not in reserved_artifact_ids:
            return artifact_id
        while True:
            artifact_id = new_id("artifact")
            if artifact_id not in self._artifacts and artifact_id not in reserved_artifact_ids:
                return artifact_id

    def _normalize_artifact(
        self,
        item: dict[str, Any],
        *,
        task: CompatibilityQueuedTask,
        runner_id: str,
        created_at: str,
        reserved_artifact_ids: set[str] | None = None,
    ) -> CompatibilityArtifactRecord:
        artifact_id = self._unique_artifact_id(
            str(item.get("artifact_id") or item.get("id") or ""),
            reserved_artifact_ids or set(),
        )
        artifact_type = str(item.get("type") or item.get("kind") or "evidence").strip() or "evidence"
        uri = str(item.get("uri") or item.get("url") or "").strip()
        metadata = self._reported_artifact_metadata(item.get("metadata"))
        return CompatibilityArtifactRecord(
            artifact_id=artifact_id,
            task_id=task.task_id,
            dispatch_id=task.dispatch_id,
            plan_id=task.plan_id,
            runner_id=runner_id,
            environment_id=task.environment_id,
            type=artifact_type,
            uri=uri,
            mime_type=item.get("mime_type") or item.get("content_type"),
            label=str(item.get("label") or item.get("name") or artifact_type).strip(),
            created_at=str(item.get("created_at") or created_at),
            metadata={
                **metadata,
                "case_ids": task.case_ids,
            },
        )

    def _reported_artifact_metadata(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            return {}
        server_controlled_keys = {
            "bucket",
            "local_path",
            "object_name",
            "original_filename",
            "size_bytes",
            "storage_backend",
            "upload_id",
            "upload_assignment_id",
            "upload_receipt_sha256",
            "runner_report_observation",
            "runner_mode_execution_observation",
            "__content_text",
        }
        return {key: metadata_value for key, metadata_value in value.items() if key not in server_controlled_keys}

    def _environment_reports(self, tasks: list[CompatibilityQueuedTask]) -> list[CompatibilityEnvironmentReport]:
        grouped: dict[str, list[CompatibilityQueuedTask]] = {}
        for task in tasks:
            grouped.setdefault(task.environment_id, []).append(task)
        reports: list[CompatibilityEnvironmentReport] = []
        for environment_id, items in sorted(grouped.items()):
            completed = sum(1 for task in items if task.status == "completed")
            failed = sum(1 for task in items if task.status == "failed")
            cancelled = sum(1 for task in items if task.status == "cancelled")
            pending = sum(1 for task in items if task.status not in {"completed", "failed", "cancelled"})
            if failed:
                status = "failed"
            elif pending:
                status = "recovery_required" if any(task.status == "recovery_required" for task in items) else "running"
            elif cancelled and completed:
                status = "partial"
            elif cancelled:
                status = "cancelled"
            else:
                status = "completed" if items else "running"
            reports.append(
                CompatibilityEnvironmentReport(
                    environment_id=environment_id,
                    total=len(items),
                    completed=completed,
                    failed=failed,
                    cancelled=cancelled,
                    pending=pending,
                    artifact_count=sum(len(task.artifacts) for task in items),
                    status=status,
                )
            )
        return reports

    def _is_recoverable_task(self, task: CompatibilityQueuedTask) -> bool:
        if task.status in {"failed", "cancelled", "recovery_required"}:
            return True
        bridge_status = str(task.metadata.get("mode_calls_execution_status") or "").strip().lower()
        return task.status == "assigned" and bridge_status in {"failed", "partial"}

    def _recoverable_task_summary(self, task: CompatibilityQueuedTask) -> str:
        if task.status == "recovery_required":
            if task.metadata.get("recovery_reason") == "automatic_retry_budget_exhausted":
                return "Automatic recovery budget exhausted; review the previous attempt before manually requeuing."
            return "Runner assignment outcome is unknown; reconcile the original attempt before manually requeuing."
        if task.result.get("summary") or task.error:
            return str(task.result.get("summary") or task.error)
        bridge_status = str(task.metadata.get("mode_calls_execution_status") or "").strip().lower()
        if task.status == "assigned" and bridge_status in {"failed", "partial"}:
            return f"Mode call bridge ended as {bridge_status}; task can be requeued."
        return "Runner task can be retried."

    def _report_summary(
        self,
        *,
        total: int,
        completed: int,
        failed: int,
        cancelled: int,
        pending: int,
        completion_rate: float,
    ) -> str:
        if total == 0:
            return "暂无兼容性测试执行任务。"
        return (
            f"兼容性 Runner 执行报告：共 {total} 个环境任务，完成 {completed}，失败 {failed}，"
            f"取消 {cancelled}，待完成 {pending}，Runner 任务完成率 {completion_rate}%。"
            "正式用例裁决尚未完成。"
        )

    def _report_markdown(self, report: CompatibilityExecutionReport, tasks: list[CompatibilityQueuedTask]) -> str:
        lines = [
            "# 兼容性测试执行报告",
            "",
            f"- Runner任务状态：{report.status}",
            "- 裁决状态：尚未进行正式用例裁决",
            f"- 总任务：{report.total_tasks}",
            f"- Runner任务完成：{report.completed_tasks}",
            f"- 失败：{report.failed_tasks}",
            f"- 取消：{report.cancelled_tasks}",
            f"- 待完成：{report.pending_tasks}",
            f"- Runner任务完成率：{report.completion_rate}%",
            f"- 证据数：{report.artifact_count}",
            "",
            "## 环境结果",
        ]
        if report.environments:
            for environment in report.environments:
                lines.append(
                    f"- {environment.environment_id}：{environment.status}，"
                    f"Runner完成 {environment.completed} / Runner失败 {environment.failed} / "
                    f"取消 {environment.cancelled} / 待完成 {environment.pending}，"
                    f"证据 {environment.artifact_count}"
                )
        else:
            lines.append("- 暂无环境执行结果。")
        lines.extend(["", "## Runner失败摘要"])
        if report.failures:
            for failure in report.failures:
                artifacts = "，证据：" + ", ".join(failure.artifact_ids[:5]) if failure.artifact_ids else ""
                lines.append(f"- {failure.environment_id} / {failure.task_id}：{failure.summary}{artifacts}")
        else:
            lines.append("- 暂无Runner失败任务。")
        lines.extend(["", "## 可重跑任务"])
        if report.recoverable_tasks:
            for task in report.recoverable_tasks[:20]:
                lines.append(
                    f"- [{task.status}] {task.environment_id} / {task.task_id}："
                    f"{task.summary or task.error or '可重新入队执行。'}"
                )
        else:
            lines.append("- 暂无可重跑任务。")
        lines.extend(["", "## 模式调用结果"])
        mode_call_lines = self._mode_call_markdown_lines(tasks)
        if mode_call_lines:
            lines.extend(mode_call_lines)
        else:
            lines.append("- 暂无模式调用结果。")
        lines.extend(["", "## 证据索引"])
        if report.artifacts:
            for artifact in report.artifacts[:20]:
                lines.append(f"- [{artifact.type}] {artifact.label or artifact.artifact_id}：{artifact.uri}")
        else:
            lines.append("- 暂无证据。")
        return "\n".join(lines)

    def _mode_call_markdown_lines(self, tasks: list[CompatibilityQueuedTask]) -> list[str]:
        lines: list[str] = []
        for task in tasks:
            raw_results = task.result.get("mode_call_results") if isinstance(task.result, dict) else None
            if not isinstance(raw_results, list) or not raw_results:
                continue
            labels: list[str] = []
            for item in raw_results[:6]:
                if not isinstance(item, dict):
                    continue
                tool_key = str(item.get("tool_key") or item.get("toolKey") or "mode-call").strip()
                status = str(item.get("status") or "unknown").strip()
                summary = str(item.get("summary") or "").strip()
                label = f"{tool_key}={status}"
                if summary:
                    label = f"{label}（{summary[:80]}）"
                labels.append(label)
            if labels:
                lines.append(f"- {task.environment_id} / {task.task_id}：{'; '.join(labels)}")
        return lines

    def _load_state(self, *, recover_interrupted=True) -> None:
        try:
            serialized = self._state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if self._shared_catalog and self._catalog_seen:
                logger.error("compatibility_runner_state_load_failed", extra={"error_type": "FileNotFoundError"})
                raise CompatibilityRunnerStateError("Previously observed compatibility catalog is unavailable.") from None
            return
        except (OSError, UnicodeError) as exc:
            logger.error("compatibility_runner_state_load_failed", extra={
                "error_type": type(exc).__name__, "error_errno": getattr(exc, "errno", None),
            })
            raise CompatibilityRunnerStateError("Compatibility runner state could not be read.") from None
        try:
            self._restore_state(serialized)
        except (ValueError, TypeError) as exc:
            # Validation errors may include result or metadata values. Log
            # only the error type; preserve the original file for recovery.
            logger.error("compatibility_runner_state_load_failed", extra={"error_type": type(exc).__name__})
            raise CompatibilityRunnerStateError("Compatibility runner state is invalid.") from None
        self._committed_state_json = serialized
        self._catalog_seen = True
        if not recover_interrupted:
            # Another API/Worker joining is not a crash of the assigned Runner.
            # Existing heartbeat/reconciliation rules retain that decision.
            return
        state_changed = False
        # Interrupted assignments retain their original evidence and position;
        # only untouched queued work remains eligible for dispatch.
        for task in list(self._tasks.values()):
            if task.status == "assigned":
                state_changed = True
                self._stage_interrupted_task_for_review(task, now=_utc_now(), source="restart")
        for runner_id, runner in list(self._runners.items()):
            active_task_ids = self._active_task_ids_for_runner(runner_id)
            if active_task_ids != runner.active_task_ids:
                state_changed = True
            self._runners[runner_id] = runner.model_copy(update={"active_task_ids": active_task_ids})
        if state_changed:
            self._save_state()
        logger.info("compatibility_runner_state_loaded", extra={
            "runner_count": len(self._runners), "task_count": len(self._tasks),
            "artifact_count": len(self._artifacts), "recovery_committed": state_changed,
        })

    def _restore_state(self, serialized: str) -> None:
        raw = json.loads(serialized)
        if not isinstance(raw, dict) or raw.get("schema_version", 1) != 1:
            raise ValueError("Unsupported runner state schema.")
        collections = []
        for name, model, id_field in (
            ("runners", CompatibilityRunnerRecord, "runner_id"),
            ("tasks", CompatibilityQueuedTask, "task_id"),
            ("artifacts", CompatibilityArtifactRecord, "artifact_id"),
        ):
            items = raw.get(name, [])
            if not isinstance(items, list):
                raise TypeError("Runner state collection must be a list.")
            records = {}
            for item in items:
                record = model.model_validate(item)
                record_id = getattr(record, id_field)
                if record_id in records:
                    raise ValueError("Duplicate runner state record identity.")
                records[record_id] = record
            collections.append(records)
        # Install only after every collection has been validated.
        self._runners, self._tasks, self._artifacts = collections

    def _save_state(self) -> None:
        temp_path = self._state_path.with_suffix(".tmp")
        try:
            payload = {
                "schema_version": 1,
                "updated_at": _utc_now(),
                "runners": [item.model_dump(mode="json") for item in self._runners.values()],
                "tasks": [item.model_dump(mode="json") for item in self._tasks.values()],
                "artifacts": [item.model_dump(mode="json") for item in self._artifacts.values()],
            }
            serialized = json.dumps(payload, ensure_ascii=False, indent=2)
            temp_path.write_text(serialized, encoding="utf-8")
            temp_path.replace(self._state_path)
        except (OSError, ValueError, TypeError) as exc:
            self._restore_state(self._committed_state_json)
            logger.error("compatibility_runner_state_save_failed", extra={
                "error_type": type(exc).__name__, "error_errno": getattr(exc, "errno", None),
                "memory_rolled_back": True,
            })
            try:
                temp_path.unlink(missing_ok=True)
            except OSError as cleanup_exc:
                logger.warning("compatibility_runner_state_temp_cleanup_failed", extra={
                    "error_type": type(cleanup_exc).__name__, "error_errno": cleanup_exc.errno,
                })
            raise CompatibilityRunnerStateError("Compatibility runner state could not be saved.") from None
        self._committed_state_json = serialized
        self._catalog_seen = True

    def _decode_base64(self, value: str) -> bytes:
        raw = str(value or "")
        if "," in raw and raw.strip().lower().startswith("data:"):
            raw = raw.split(",", 1)[1]
        return base64.b64decode(raw, validate=True)

    async def _store_uploaded_artifact(
        self,
        *,
        artifact_id: str,
        task: CompatibilityQueuedTask,
        payload: CompatibilityArtifactUploadRequest,
        content: bytes,
    ) -> tuple[str, dict[str, Any]]:
        filename = self._safe_filename(payload.filename or f"{artifact_id}.bin")
        content_type = payload.mime_type or self._content_type(filename)
        object_prefix = f"compatibility/{task.plan_id}/{task.dispatch_id}/{task.task_id}/{artifact_id}"
        if self._artifact_storage_service is not None and getattr(self._artifact_storage_service, "enabled", False):
            stored = await self._artifact_storage_service.store_uploaded_bytes(
                content=content,
                filename=filename,
                object_prefix=object_prefix,
                content_type=content_type,
            )
            return str(stored.get("uri") or stored.get("path")), {
                "storage_backend": stored.get("storage_backend", "rustfs"),
                "bucket": stored.get("bucket", ""),
                "object_name": stored.get("object_name", ""),
            }

        storage_key = self._safe_filename(artifact_id)
        directory = self._local_artifact_root / "compatibility" / storage_key[-2:]
        directory.mkdir(parents=True, exist_ok=True)
        path = (directory / storage_key).resolve()
        root = self._local_artifact_root.resolve()
        if root not in path.parents:
            raise ValueError("Artifact path escaped local artifact root.")
        path.write_bytes(content)
        return f"/api/v1/compatibility/artifacts/{artifact_id}/content", {
            "storage_backend": "local",
            "local_path": str(path),
        }

    def _safe_filename(self, value: str) -> str:
        normalized = "".join(ch if ch.isalnum() or ch in {"-", "_", "."} else "_" for ch in str(value))
        return normalized.strip("._") or "artifact"

    def _content_type(self, filename: str) -> str:
        guessed, _ = mimetypes.guess_type(filename)
        return guessed or "application/octet-stream"

    async def _delete_stored_artifact(self, uri: str, metadata: dict[str, Any]) -> None:
        try:
            if uri.startswith("rustfs://") and self._artifact_storage_service is not None:
                await self._artifact_storage_service.delete_object_uri(uri)
                return
            local_path = str(metadata.get("local_path") or "").strip()
            if local_path:
                path = Path(local_path).resolve()
                root = self._local_artifact_root.resolve()
                if path != root and root in path.parents:
                    path.unlink(missing_ok=True)
        except Exception as exc:
            logger.warning("compatibility_artifact_cleanup_failed", extra={"error_type": type(exc).__name__})

    def _active_task_ids_for_runner(self, runner_id: str) -> list[str]:
        return sorted(
            task.task_id
            for task in self._tasks.values()
            if task.status == "assigned" and task.assigned_runner_id == runner_id
        )

    def _ensure_runner_can_write_task(self, runner_id: str, task: CompatibilityQueuedTask) -> None:
        if runner_id not in self._runners:
            raise CompatibilityRunnerNotFound(runner_id)
        if task.assigned_runner_id != runner_id:
            if task.assigned_runner_id:
                raise PermissionError(f"Task {task.task_id} is assigned to {task.assigned_runner_id}.")
            raise PermissionError(f"Task {task.task_id} is not assigned to runner {runner_id}.")
        if task.status == "recovery_required":
            logger.warning("compatibility_task_recovery_write_rejected", extra={
                "task_id": task.task_id, "runner_id": runner_id,
                "assignment_id": task.metadata.get("assignment_id"),
                "recovery_reason": task.metadata.get("recovery_reason"),
            })
            raise PermissionError(f"Task {task.task_id} requires recovery review before Runner writes can continue.")

    def _ensure_task_can_be_reported(self, task: CompatibilityQueuedTask) -> None:
        if task.status != "assigned":
            raise PermissionError(f"Task {task.task_id} is already {task.status} and cannot be reported again.")

    def _ensure_assignment_matches(
        self, task: CompatibilityQueuedTask, assignment_id: str | None, *, strict: bool = False,
    ) -> None:
        if assignment_id is None and not strict and not task.metadata.get("assignment_fencing_required"):
            return  # Legacy clients have not negotiated the assignment protocol.
        current = task.metadata.get("assignment_id")
        if not current or assignment_id != current:
            logger.warning("compatibility_task_assignment_rejected", extra={
                "task_id": task.task_id, "runner_id": task.assigned_runner_id,
                "assignment_id_supplied": assignment_id is not None,
            })
            raise PermissionError(f"Task {task.task_id} assignment no longer matches this request.")
