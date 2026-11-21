from __future__ import annotations

import argparse
import base64
import hashlib
from http.client import HTTPException
import json
import logging
import platform
import sqlite3
import time
import traceback
from pathlib import Path
from typing import Any
from urllib import error, request
from urllib.parse import quote, urlencode

from pydantic import ValidationError

from src.application.compatibility.runner_journal import (
    RunnerJournal,
    MODE_CALLS_EXECUTION_MARKER,
    reconcile_runner_journal_entry,
)
from src.schemas.compatibility_runner import (
    CompatibilityModeExecutionQuery,
    CompatibilityQueuedTask,
    CompatibilityRunnerJournalReconciliation,
    runner_mode_definition,
    runner_mode_definition_sha256,
    validate_runner_mode_response,
)

DEFAULT_BASE_URL = "http://127.0.0.1:1032"
LOGGER = logging.getLogger(__name__)


class CompatibilityModeExecutionRecoveryError(RuntimeError):
    """Keep the journal when operation identity or query evidence is invalid."""


def _json_request(base_url: str, path: str, *, method: str = "GET", payload: dict[str, Any] | None = None) -> Any:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = request.Request(base_url.rstrip("/") + path, data=data, headers=headers, method=method)
    with request.urlopen(req, timeout=30) as response:
        body = response.read().decode("utf-8")
    return json.loads(body) if body else None


class CompatibilityRunnerClient:
    def __init__(
        self,
        *,
        base_url: str,
        runner_id: str,
        name: str,
        capabilities: list[str],
        devices: list[str],
        max_parallel: int,
        poll_interval: float,
        executor: str,
        metadata: dict[str, Any] | None = None,
        state_file: str | Path | None = None,
    ) -> None:
        self.base_url = base_url
        self.runner_id = runner_id
        self.name = name
        self.capabilities = capabilities
        self.devices = devices
        self.max_parallel = max(1, max_parallel)
        self.poll_interval = max(1.0, poll_interval)
        self.executor = executor
        self.metadata = metadata or {}
        self.active_task_ids: list[str] = []
        self._idempotent_uploads = False
        self._idempotent_polls = False
        self._poll_next_sequence = 1
        self._poll_epoch = ""
        self.journal = RunnerJournal(state_file, base_url=base_url, runner_id=runner_id)

    def close(self) -> None:
        self.journal.close()

    def register(self) -> None:
        record = _json_request(
            self.base_url,
            "/api/v1/compatibility/runners/register",
            method="POST",
            payload={
                "runner_id": self.runner_id,
                "name": self.name,
                "os": platform.platform(),
                "capabilities": self.capabilities,
                "devices": self.devices,
                "max_parallel": self.max_parallel,
                "metadata": {
                    **{key: value for key, value in self.metadata.items() if key not in {"artifact_upload_idempotency_version", "poll_request_idempotency_version", "poll_next_sequence", "poll_receipt", "poll_epoch"}},
                    "runner_kind": "compatibility_runner_client",
                    "executor": self.executor,
                    "python": platform.python_version(),
                    "assignment_fencing_version": 1,
                },
            },
        )
        self._idempotent_uploads = (record.get("metadata") or {}).get("artifact_upload_idempotency_version") == 1
        self._idempotent_polls = (record.get("metadata") or {}).get("poll_request_idempotency_version") == 1
        self._poll_next_sequence = (record.get("metadata") or {}).get("poll_next_sequence", 1)
        self._poll_epoch = (record.get("metadata") or {}).get("poll_epoch", "")
        print(f"registered runner={record.get('runner_id')} status={record.get('status')}")

    def heartbeat(self, status: str = "online") -> None:
        _json_request(
            self.base_url,
            f"/api/v1/compatibility/runners/{self.runner_id}/heartbeat",
            method="POST",
            payload={
                "status": status,
                "active_task_ids": self.active_task_ids,
                "metadata": {"last_seen_by": "compatibility_runner_client"},
            },
        )

    def poll(self) -> list[dict[str, Any]]:
        pending = self.journal.pending_poll()
        if pending is not None and not self._idempotent_polls:
            raise RuntimeError("Pending Runner poll requires the original server's idempotent poll protocol.")
        if self._idempotent_polls:
            pending = self.journal.begin_poll(limit=self.max_parallel, sequence=self._poll_next_sequence, epoch=self._poll_epoch)
            query = urlencode({"limit": pending["poll_limit"], "request_id": pending["request_id"],
                               "sequence": pending["sequence"], "epoch": pending["epoch"]})
        else:
            query = urlencode({"limit": self.max_parallel})
        response = _json_request(
            self.base_url,
            f"/api/v1/compatibility/runners/{self.runner_id}/tasks/poll?{query}",
            method="POST",
        )
        tasks = list(response.get("tasks") or [])
        if pending is not None:
            self.journal.complete_poll(pending["request_id"], tasks)
            self._poll_next_sequence = pending["sequence"] + 1
        return tasks

    def reconcile_journal(self) -> list[CompatibilityRunnerJournalReconciliation]:
        """Read each journal entry and exact server snapshot; never ACK or retry.

        The ordinary task list reaps stale assignments, so it is deliberately
        not used as a fallback, even against older servers.  A missing snapshot
        remains unknown and transport/server errors are preserved for callers.
        """
        results: list[CompatibilityRunnerJournalReconciliation] = []
        for entry in self.journal.entries():
            task_id = entry["task"]["task_id"]
            try:
                snapshot = _json_request(
                    self.base_url,
                    f"/api/v1/compatibility/tasks/{quote(task_id, safe='')}/snapshot",
                )
            except error.HTTPError as exc:
                if exc.code != 404:
                    raise
                snapshot = None
                missing = True
            else:
                missing = False
            try:
                if not missing and not isinstance(snapshot, dict):
                    raise ValueError("Runner task snapshot must be an object.")
                result = reconcile_runner_journal_entry(
                    runner_id=self.runner_id, entry=entry, server_task=snapshot,
                )
            except (ValidationError, ValueError, KeyError, TypeError) as exc:
                LOGGER.error("compatibility_runner_reconciliation_invalid", extra={
                    "task_id": task_id, "runner_id": self.runner_id, "error_type": type(exc).__name__,
                })
                # Validation diagnostics may contain entire private result bodies.
                raise RuntimeError(f"Runner reconciliation data is invalid for task {task_id}.") from None
            LOGGER.log(
                logging.WARNING if result.status in {"unknown", "drifted"} else logging.INFO,
                "compatibility_runner_journal_reconciled",
                extra={
                    "runner_id": result.runner_id, "task_id": result.task_id,
                    "assignment_id": result.assignment_id, "journal_phase": result.journal_phase,
                    "server_status": result.server_status, "status": result.status, "reason_code": result.reason_code,
                },
            )
            results.append(result)
        return results

    def report(self, task_id: str, payload: dict[str, Any]) -> None:
        _json_request(
            self.base_url,
            f"/api/v1/compatibility/runners/{self.runner_id}/tasks/{task_id}/report",
            method="POST",
            payload=payload,
        )

    def upload_artifact(
        self,
        task_id: str,
        *,
        filename: str,
        content: bytes,
        artifact_type: str,
        label: str,
        mime_type: str,
        metadata: dict[str, Any] | None = None,
        assignment_id: str | None = None,
        upload_id: str | None = None,
    ) -> dict[str, Any]:
        return _json_request(
            self.base_url,
            f"/api/v1/compatibility/runners/{self.runner_id}/tasks/{task_id}/artifacts/upload",
            method="POST",
            payload={
                "filename": filename,
                "content_base64": base64.b64encode(content).decode("ascii"),
                "type": artifact_type,
                "label": label,
                "mime_type": mime_type,
                "metadata": metadata or {},
                "assignment_id": assignment_id,
                "upload_id": upload_id,
            },
        )

    def execute_mode_calls(self, task: dict[str, Any]) -> dict[str, Any]:
        task_id = str(task.get("task_id") or "")
        if not task_id:
            raise ValueError("Compatibility task is missing task_id.")
        metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        assignment_id = metadata.get("assignment_id")
        suffix = "?" + urlencode({"assignment_id": assignment_id}) if assignment_id else ""
        try:
            response = _json_request(
                self.base_url,
                f"/api/v1/compatibility/runners/{self.runner_id}/tasks/{task_id}/mode-calls/execute{suffix}",
                method="POST",
            )
            validate_runner_mode_response(response, task_id=task_id, runner_id=self.runner_id,
                mode_calls=task.get("mode_calls") or [])
            return response
        except (HTTPException, ConnectionError, ValueError, KeyError, TypeError) as exc:
            LOGGER.error("compatibility_mode_execution_response_invalid", extra={"task_id": task_id,
                "runner_id": self.runner_id, "assignment_id": assignment_id, "error_type": type(exc).__name__})
            raise CompatibilityModeExecutionRecoveryError("Mode execution response is invalid; preserve the journal.") from None

    def execute_task(self, task: dict[str, Any]) -> dict[str, Any]:
        metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        mode_calls = task.get("mode_calls") if isinstance(task.get("mode_calls"), list) else []
        if self.executor == "dry-run":
            return self._dry_run_result(task, metadata, mode_calls)
        if self.executor == "server-mode-calls":
            return self._execute_server_mode_calls_task(task, metadata, mode_calls)
        if self.executor in {"auto", "http-smoke"} and self._is_web_task(metadata):
            return self._execute_http_smoke_task(task, metadata, mode_calls)
        return {
            "status": "failed",
            "result": {
                "summary": "No real executor is configured for this compatibility runner.",
                "environment_id": task.get("environment_id"),
                "planned_mode_calls": mode_calls,
            },
            "artifacts": [],
            "error": "executor_not_configured",
            "metadata": {"executor": "none"},
        }

    def _execute_server_mode_calls_task(
        self,
        task: dict[str, Any],
        metadata: dict[str, Any],
        mode_calls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        product_type = self._product_type(metadata)
        if product_type and product_type not in {"web", "h5"}:
            return {
                "status": "failed",
                "result": {
                    "summary": (
                        "server-mode-calls only executes center-system tool calls; "
                        f"{product_type} compatibility tasks require an external runner/provider executor."
                    ),
                    "environment_id": task.get("environment_id"),
                    "planned_mode_calls": [call.get("tool_key") for call in mode_calls if isinstance(call, dict)],
                    "product_type": product_type,
                },
                "artifacts": [],
                "error": "executor_requires_external_runner",
                "metadata": {
                    "executor": "server_mode_calls",
                    "unsupported_product_type": product_type,
                },
            }
        if not mode_calls:
            return {
                "status": "completed",
                "result": {
                    "summary": "Compatibility task has no planned mode calls.",
                    "environment_id": task.get("environment_id"),
                    "mode_call_results": [],
                },
                "artifacts": [],
                "error": None,
                "metadata": {"executor": "server_mode_calls", "mode_bridge_status": "completed"},
            }
        # Only this built-in consumer shares the recovery report projection.
        # A custom SDK consumer may transform a bridge response differently;
        # executing a bridge alone does not prove its intended task report.
        try:
            marked = self.journal.mark_mode_execution(task)
        except (RuntimeError, ValueError, sqlite3.Error) as exc:
            LOGGER.error("compatibility_mode_execution_marker_failed", extra={"task_id": task.get("task_id"),
                "runner_id": self.runner_id, "assignment_id": metadata.get("assignment_id"), "error_type": type(exc).__name__})
            raise CompatibilityModeExecutionRecoveryError("Mode execution journal could not be marked.") from None
        if not marked:
            LOGGER.warning("compatibility_mode_execution_without_journal", extra={"task_id": task.get("task_id"),
                "runner_id": self.runner_id, "assignment_id": metadata.get("assignment_id")})
        bridge_result = self.execute_mode_calls(task)
        return self._mode_call_report(task, bridge_result)

    def _mode_call_report(self, task: dict[str, Any], bridge_result: dict[str, Any]) -> dict[str, Any]:
        """One report projection for the live bridge and its verified saved result."""
        bridge_status = str(bridge_result.get("status") or "").strip().lower()
        failed = bridge_status != "completed" or bridge_result.get("ok") is False
        bridge_summary = str(
            bridge_result.get("summary") or "Compatibility mode calls executed by center-system bridge."
        )
        return {
            "status": "failed" if failed else "completed",
            "result": {
                "summary": (
                    f"Compatibility mode bridge did not complete ({bridge_status or 'unknown'}): {bridge_summary}"
                    if failed
                    else bridge_summary
                ),
                "environment_id": task.get("environment_id"),
                "mode_call_count": bridge_result.get("mode_call_count", len(task.get("mode_calls") or [])),
                "mode_call_results": bridge_result.get("mode_call_results") or [],
            },
            "artifacts": [],
            "error": bridge_result.get("error") or (f"mode_bridge_{bridge_status or 'unknown'}" if failed else None),
            "metadata": {
                "executor": "server_mode_calls",
                "mode_bridge_status": bridge_status or "completed",
            },
        }

    def _recover_mode_execution(self, entry: dict[str, Any]) -> None:
        task_id, assignment = entry["task"]["task_id"], entry["assignment"]
        try:
            local = CompatibilityQueuedTask.model_validate(entry["task"])
            if local.assigned_runner_id != self.runner_id or local.metadata.get("assignment_id") != assignment:
                raise ValueError("Mode execution journal identity changed.")
            try:
                raw = _json_request(self.base_url,
                    f"/api/v1/compatibility/runners/{quote(self.runner_id, safe='')}/tasks/{quote(task_id, safe='')}/mode-calls/execution?"
                    + urlencode({"assignment_id": assignment}))
            except error.HTTPError as exc:
                if exc.code not in {404, 409}:
                    raise
                # Old servers may lack this read port. Never fall back to a
                # mutating task list or replay the original POST.
                self.journal.update(assignment, "review", reason=f"mode_query_http_{exc.code}")
                return
            result = CompatibilityModeExecutionQuery.model_validate(raw)
            if (runner_mode_definition_sha256(raw) != runner_mode_definition_sha256(result.model_dump(mode="json"))
                or (result.runner_id, result.task_id, result.assignment_id) != (self.runner_id, task_id, assignment)):
                raise ValueError("Mode execution query identity/format changed.")
            if result.evidence is not None:
                reference = result.evidence.reference
                if (any(getattr(reference, field) != getattr(local, field)
                        for field in ("task_id", "dispatch_id", "plan_id", "environment_id"))
                    or reference.definition_sha256 != runner_mode_definition_sha256(runner_mode_definition(local))):
                    raise ValueError("Mode execution query differs from the journal definition.")
        except (ValidationError, ValueError, KeyError, TypeError) as exc:
            LOGGER.error("compatibility_mode_execution_recovery_invalid", extra={"task_id": task_id,
                "runner_id": self.runner_id, "assignment_id": assignment, "error_type": type(exc).__name__})
            raise CompatibilityModeExecutionRecoveryError("Mode execution recovery data is invalid; preserve the journal.") from None
        LOGGER.info("compatibility_mode_execution_reconciled", extra={"task_id": task_id,
            "runner_id": self.runner_id, "assignment_id": assignment, "status": result.status,
            "recovery_reason": result.reason_code})
        if result.status != "available":
            self.journal.update(assignment, "review", reason=result.reason_code)
            return
        payload = self._mode_call_report(entry["task"], result.evidence.response)
        payload["assignment_id"] = assignment
        marker = entry.get("payload") if isinstance(entry.get("payload"), dict) else {}
        if isinstance(marker.get("runner_execution_id"), str):
            payload["runner_execution_id"] = marker["runner_execution_id"]
        # Must commit before upload/report. A failed SQLite write leaves the
        # same executing marker for another read, never another execution.
        self.journal.update(assignment, "executed", payload=payload)

    def run_once(self) -> int:
        self.heartbeat()
        for entry in self.journal.entries():
            if entry["phase"] == "executing" and entry["reason"] == MODE_CALLS_EXECUTION_MARKER:
                self._recover_mode_execution(entry)
                continue
            if (entry["phase"] in {"executing", "uploading"}
                    or (entry["phase"] == "uploading_idempotent" and not self._idempotent_uploads)):
                self.journal.update(entry["assignment"], "review", reason="unknown_" + entry["phase"])
                print(f"runner_recovery_review task={entry['task']['task_id']} phase={entry['phase']}")
        pending = [entry for entry in self.journal.entries() if entry["phase"] not in {"review", "conflict"}]
        if not pending:
            self.journal.enqueue(self.poll())
            pending = [entry for entry in self.journal.entries() if entry["phase"] not in {"review", "conflict"}]
        if not pending:
            print("no tasks")
            return 0
        return self._deliver_entries(pending)

    def recover_mode_assignment(self, assignment: str) -> int:
        """Explicitly recheck one formerly running mode call, never execute it.

        Review stays the default. Only an operator-selected original assignment
        may re-enter the same verified mode-result projection used after a
        lost response; the delivery loop receives only its saved executed row.
        """
        entries = [entry for entry in self.journal.entries() if entry["assignment"] == assignment]
        if (not self.journal.durable or len(entries) != 1
                or entries[0]["phase"] != "review" or entries[0]["reason"] != "execution_running"):
            raise CompatibilityModeExecutionRecoveryError(
                "Mode review recovery requires one original running review assignment.")
        LOGGER.info("compatibility_mode_review_recovery_requested", extra={
            "task_id": entries[0]["task"]["task_id"], "runner_id": self.runner_id,
            "assignment_id": assignment, "automatic_replay": False})
        self.register()
        self.heartbeat()
        self._recover_mode_execution(entries[0])
        current, = [entry for entry in self.journal.entries() if entry["assignment"] == assignment]
        if current["phase"] != "executed":
            return 0
        return self._deliver_entries([current])

    def _deliver_entries(self, pending: list[dict[str, Any]]) -> int:
        processed = 0
        for entry in pending:
            task = entry["task"]
            task_id = task["task_id"]
            assignment = entry["assignment"]
            self.active_task_ids.append(task_id)
            try:
                self.heartbeat(status="busy")
                if entry["phase"] == "queued":
                    if (task.get("metadata") or {}).get("assignment_id") and not self._assignment_is_current(task):
                        self.journal.update(assignment, "conflict", reason="assignment_superseded")
                        print(f"runner_assignment_conflict task={task_id}")
                        continue
                    self.journal.update(assignment, "executing")
                    has_assignment = bool((task.get("metadata") or {}).get("assignment_id"))
                    runner_execution_id = (
                        self.journal.begin_external_execution(task)
                        if self.executor != "server-mode-calls" and has_assignment else None
                    )
                    try:
                        payload = self.execute_task(task)
                    except (error.HTTPError, error.URLError, TimeoutError, CompatibilityModeExecutionRecoveryError):
                        # A remote tool may have committed before transport failed.
                        raise
                    except Exception as exc:
                        payload = {
                            "status": "failed", "result": {"summary": str(exc)}, "artifacts": [],
                            "error": traceback.format_exc(), "metadata": {"executor": "compatibility_runner_client"},
                        }
                    if runner_execution_id is not None:
                        payload["runner_execution_id"] = runner_execution_id
                    metadata = task.get("metadata") or {}
                    if metadata.get("assignment_id"):
                        payload["assignment_id"] = metadata["assignment_id"]
                    self.journal.update(assignment, "executed", payload=payload)
                    entry["phase"], entry["payload"] = "executed", payload
                payload = entry["payload"]
                if entry["phase"] in {"executed", "uploading_idempotent"}:
                    idempotent = self._idempotent_uploads and bool((task.get("metadata") or {}).get("assignment_id"))
                    self.journal.update(assignment, "uploading_idempotent" if idempotent else "uploading")
                    uploaded = self._upload_execution_artifacts(task, payload)
                    if uploaded:
                        payload["artifacts"] = []
                        payload.setdefault("metadata", {})["uploaded_artifact_ids"] = [
                            item.get("artifact_id") for item in uploaded if isinstance(item, dict)
                        ]
                    self.journal.update(assignment, "report_ready", payload=payload)
                self.report(task_id, payload)
                self.journal.acknowledge(assignment)
                processed += 1
                print(f"reported task={task_id} status={payload.get('status')}")
            except error.HTTPError as exc:
                if exc.code not in {404, 409}:
                    raise
                self.journal.update(assignment, "conflict", reason=f"http_{exc.code}")
                print(f"runner_delivery_conflict task={task_id} http_status={exc.code}")
            finally:
                self.active_task_ids = [item for item in self.active_task_ids if item != task_id]
        self.heartbeat()
        return processed

    def _assignment_is_current(self, task: dict[str, Any]) -> bool:
        records = _json_request(self.base_url, "/api/v1/compatibility/tasks?" + urlencode({"runner_id": self.runner_id}))
        assignment = task["metadata"]["assignment_id"]
        return any(
            item.get("task_id") == task["task_id"] and item.get("status") == "assigned"
            and item.get("assigned_runner_id") == self.runner_id
            and (item.get("metadata") or {}).get("assignment_id") == assignment
            for item in records
        )

    def serve_forever(self) -> None:
        registered = False
        while True:
            try:
                if not registered:
                    self.register()
                    registered = True
                self.run_once()
            except (error.HTTPError, error.URLError, TimeoutError) as exc:
                print(f"runner loop error: {exc}")
                registered = False
            time.sleep(self.poll_interval)

    def _dry_run_result(
        self,
        task: dict[str, Any],
        metadata: dict[str, Any],
        mode_calls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        environment = metadata.get("environment") if isinstance(metadata.get("environment"), dict) else {}
        product = metadata.get("product") if isinstance(metadata.get("product"), dict) else {}
        return {
            "status": "completed",
            "result": {
                "summary": "Dry-run compatibility task accepted by runner.",
                "environment_id": task.get("environment_id"),
                "environment": environment,
                "product_name": product.get("name"),
                "case_count": len(task.get("case_ids") or []),
                "planned_mode_calls": [call.get("tool_key") for call in mode_calls if isinstance(call, dict)],
            },
            "artifacts": [],
            "metadata": {"executor": "dry_run"},
        }

    def _execute_http_smoke_task(
        self,
        task: dict[str, Any],
        metadata: dict[str, Any],
        mode_calls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        url = self._entrypoint_url(metadata)
        started = time.perf_counter()
        result: dict[str, Any] = {
            "url": url,
            "environment_id": task.get("environment_id"),
            "planned_mode_calls": [call.get("tool_key") for call in mode_calls if isinstance(call, dict)],
        }
        if not url:
            return {
                "status": "failed",
                "result": {**result, "summary": "HTTP smoke executor could not find a Web/H5 entrypoint URL."},
                "artifacts": [],
                "error": "missing_entrypoint_url",
                "metadata": {"executor": "http_smoke"},
            }
        try:
            req = request.Request(url, headers={"User-Agent": "CompatibilityRunner/1.0"})
            with request.urlopen(req, timeout=20) as response:
                body = response.read(4096)
                status_code = int(getattr(response, "status", 200))
                content_type = response.headers.get("content-type", "")
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            ok = 200 <= status_code < 400
            result.update(
                {
                    "status_code": status_code,
                    "duration_ms": duration_ms,
                    "content_type": content_type,
                    "body_excerpt": body.decode("utf-8", errors="replace")[:1000],
                    "summary": f"HTTP smoke {'passed' if ok else 'failed'}: {status_code} in {duration_ms} ms.",
                }
            )
            return {
                "status": "completed" if ok else "failed",
                "result": result,
                "artifacts": [],
                "error": None if ok else f"http_status_{status_code}",
                "metadata": {"executor": "http_smoke"},
            }
        except error.HTTPError as exc:
            body = exc.read(4096)
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            result.update(
                {
                    "status_code": exc.code,
                    "duration_ms": duration_ms,
                    "content_type": exc.headers.get("content-type", ""),
                    "body_excerpt": body.decode("utf-8", errors="replace")[:1000],
                    "summary": f"HTTP smoke failed: {exc.code} in {duration_ms} ms.",
                }
            )
            return {
                "status": "failed",
                "result": result,
                "artifacts": [],
                "error": f"http_status_{exc.code}",
                "metadata": {"executor": "http_smoke"},
            }
        except Exception:
            duration_ms = round((time.perf_counter() - started) * 1000, 2)
            result.update(
                {
                    "duration_ms": duration_ms,
                    "summary": "HTTP smoke failed before receiving a response.",
                }
            )
            return {
                "status": "failed",
                "result": result,
                "artifacts": [],
                "error": traceback.format_exc(),
                "metadata": {"executor": "http_smoke"},
            }

    def _upload_execution_artifacts(self, task: dict[str, Any], payload: dict[str, Any]) -> list[dict[str, Any]]:
        task_id = str(task.get("task_id") or "")
        if not task_id:
            return []
        summary = str((payload.get("result") or {}).get("summary") or "")
        metadata = task.get("metadata") if isinstance(task.get("metadata"), dict) else {}
        artifact = self.upload_artifact(
            task_id,
            filename=f"{task_id}_runner_log.json",
            content=json.dumps(
                {
                    "task_id": task_id,
                    "status": payload.get("status"),
                    "summary": summary,
                    "environment_id": task.get("environment_id"),
                    "result": payload.get("result") or {},
                    "planned_mode_calls": (payload.get("result") or {}).get("planned_mode_calls", []),
                },
                ensure_ascii=False,
                indent=2,
            ).encode("utf-8"),
            artifact_type="runner_log",
            label="Runner execution log",
            mime_type="application/json",
            metadata={"preview": summary[:240]},
            assignment_id=metadata.get("assignment_id"),
            upload_id="runner-log-v1" if self._idempotent_uploads and metadata.get("assignment_id") else None,
        )
        return [artifact]

    def _is_web_task(self, metadata: dict[str, Any]) -> bool:
        return self._product_type(metadata) in {"web", "h5"}

    def _product_type(self, metadata: dict[str, Any]) -> str:
        manifest = metadata.get("product_access_manifest") if isinstance(metadata.get("product_access_manifest"), dict) else {}
        product = metadata.get("product") if isinstance(metadata.get("product"), dict) else {}
        return str(manifest.get("product_type") or product.get("product_type") or "").strip()

    def _entrypoint_url(self, metadata: dict[str, Any]) -> str:
        manifest = metadata.get("product_access_manifest") if isinstance(metadata.get("product_access_manifest"), dict) else {}
        entrypoint = manifest.get("entrypoint") if isinstance(manifest.get("entrypoint"), dict) else {}
        product = metadata.get("product") if isinstance(metadata.get("product"), dict) else {}
        url = str(entrypoint.get("url") or product.get("entrypoint") or "").strip()
        return url if url.startswith(("http://", "https://")) else ""


def _split_csv(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def _parse_metadata_json(value: str) -> dict[str, Any]:
    raw = str(value or "").strip()
    if not raw:
        return {}
    try:
        metadata = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(f"--metadata-json must be valid JSON: {exc}") from exc
    if not isinstance(metadata, dict):
        raise SystemExit("--metadata-json must decode to a JSON object.")
    return metadata


def main() -> None:
    parser = argparse.ArgumentParser(description="Compatibility testing runner client.")
    parser.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help="Enterprise AI QA Agent server URL. (default: %(default)s)",
    )
    parser.add_argument("--runner-id", default=f"compat-runner-{platform.node() or 'local'}")
    parser.add_argument("--name", default="Local Compatibility Runner")
    parser.add_argument("--capabilities", default="local_browser,playwright,chrome,edge,firefox")
    parser.add_argument("--devices", default="")
    parser.add_argument(
        "--metadata-json",
        default="",
        help='Additional runner metadata as JSON, e.g. {"os_version":"14","browser_versions":{"chrome":"120.0"}}.',
    )
    parser.add_argument("--max-parallel", type=int, default=1)
    parser.add_argument("--poll-interval", type=float, default=5.0)
    run_mode = parser.add_mutually_exclusive_group()
    run_mode.add_argument("--once", action="store_true", help="Register and process one polling cycle.")
    run_mode.add_argument("--reconcile-only", action="store_true",
                          help="Read an existing journal against task snapshots; never register, ACK or execute.")
    run_mode.add_argument("--recover-mode-assignment", metavar="ASSIGNMENT",
                          help="Explicitly recheck one original running review and deliver its verified saved result; never execute or poll.")
    parser.add_argument("--state-file", help="Local SQLite recovery journal; use a stable private local path.")
    parser.add_argument(
        "--executor",
        choices=["dry-run", "http-smoke", "server-mode-calls", "auto", "none"],
        default="dry-run",
        help=(
            "Task executor. auto currently runs HTTP smoke for Web/H5 and fails unsupported product types; "
            "server-mode-calls asks the center system to execute the task's approved mode_calls."
        ),
    )
    parser.add_argument("--no-dry-run", action="store_true", help="Deprecated alias for --executor none.")
    args = parser.parse_args()
    identity = json.dumps([args.base_url.rstrip("/"), args.runner_id], ensure_ascii=False).encode("utf-8")
    state_file = args.state_file or Path(".compatibility-runner") / (hashlib.sha256(identity).hexdigest()[:20] + ".sqlite3")
    if (args.reconcile_only or args.recover_mode_assignment is not None) and not Path(state_file).is_file():
        parser.error("Review operations require an existing Runner journal; preserve the original --state-file.")

    client = CompatibilityRunnerClient(
        base_url=args.base_url,
        runner_id=args.runner_id,
        name=args.name,
        capabilities=_split_csv(args.capabilities),
        devices=_split_csv(args.devices),
        max_parallel=args.max_parallel,
        poll_interval=args.poll_interval,
        executor="none" if args.no_dry_run else args.executor,
        metadata=_parse_metadata_json(args.metadata_json),
        state_file=state_file,
    )
    try:
        if args.recover_mode_assignment is not None:
            client.recover_mode_assignment(args.recover_mode_assignment)
        elif args.reconcile_only:
            for result in client.reconcile_journal():
                print(result.model_dump_json())
        elif args.once:
            client.register()
            client.run_once()
        else:
            client.serve_forever()
    finally:
        client.close()


if __name__ == "__main__":
    main()
