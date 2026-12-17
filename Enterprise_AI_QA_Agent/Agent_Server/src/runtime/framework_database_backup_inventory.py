"""Read all configured application reference tables in one PostgreSQL snapshot.

This is a maintenance inventory, not proof of producer quiescence, object bytes,
or a restore point shared with other stores. Unlike a selected-checkpoint closure,
it keeps forks, child namespaces, queued bindings and unbound checkpoint records.
"""
from __future__ import annotations

import asyncio
from contextlib import closing
from datetime import datetime
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import stat
from typing import Literal
from collections.abc import Sequence
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator
from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_sql
from src.runtime import framework_consistent_backup as closure_reader
from src.runtime.framework_consistent_backup import (
    BackupClosureError, FrameworkBackupArtifactReference, FrameworkBackupObjectReference,
    _model_evidence_objects, _publish_backup_model, _resolve_tool_artifact_objects, _table_name, _tool_artifact_references,
    backup_object_references,
)
from src.runtime.framework_object_backup import ObjectBackupReference, backup_framework_objects
from src.runtime.postgres_resource_cleanup_store import reconcile_cleanup_receipt
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.schemas.resource_cleanup_receipt import validate_cleanup_result_commit
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.api_docs import ApiDocRecord, ApiDocSubmission, ApiDocVersionRecord, ApiDocumentAsset
from src.schemas.generation_receipts import GenerationObject


LOGGER = logging.getLogger(__name__)


def _task_activity_captured(table_presence: Mapping[str, bool]) -> bool:
    """Only claim task-state coverage when the task table was observed."""

    return bool(table_presence.get("agent_task", False))


def _approval_activity_captured(table_presence: Mapping[str, bool]) -> bool:
    """Only claim approval coverage when the approval table was observed."""

    return bool(table_presence.get("approval", False))


def _resource_activity_captured(table_presence: Mapping[str, bool], label: str) -> bool:
    """Only claim resource coverage when the corresponding table was observed."""

    return bool(table_presence.get(label, False))


def _memory_activity_captured(table_presence: Mapping[str, bool]) -> bool:
    """Require the Memory source and every derived journal for full coverage."""

    return all(bool(table_presence.get(label, False)) for label in (
        "memory", "memory_embedding_operations", "memory_vector_replicas",
        "memory_vector_queries", "memory_vector_repairs"))


class FrameworkCheckpointBlobInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    channel: str
    version: str


class FrameworkCheckpointWriteInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    checkpoint_id: str
    task_id: str
    index: int
    channel: str
    task_path: str | None


class FrameworkCheckpointInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    thread_id: str
    checkpoint_namespace: str
    binding_id: str | None
    checkpoint_parents: dict[str, str | None]
    blobs: tuple[FrameworkCheckpointBlobInventory, ...]
    writes: tuple[FrameworkCheckpointWriteInventory, ...]

    @property
    def unresolved_parent_ids(self) -> tuple[str, ...]:
        return tuple(sorted({parent for parent in self.checkpoint_parents.values()
            if parent is not None and parent not in self.checkpoint_parents}))


class FrameworkApiDocumentAssetReference(BaseModel):
    """Durable API document asset identity across current and historical versions."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    asset_id: str = Field(min_length=1)
    document_id: str = Field(min_length=1)
    version_id: str | None = Field(default=None, min_length=1)
    kind: str = Field(min_length=1)
    filename: str = Field(min_length=1)
    content_type: str = Field(min_length=1)
    storage_uri: str = Field(pattern=r"^rustfs://[^/]+/.+")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, strict=True)
    reason: str = Field(min_length=1)


class FrameworkDocumentOperationObjectReference(BaseModel):
    """Durable document operation object identity without operation bodies."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation: Literal["parse", "diff", "impact"]
    source_kind: Literal["snapshot", "failure_artifact", "input_checkpoint", "call_request", "call_response",
        "response_result", "manifest", "reasoning_plan"]
    source_id: str = Field(min_length=1)
    storage_uri: str = Field(pattern=r"^rustfs://[^/]+/.+")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, strict=True)


class FrameworkLocalFileReference(BaseModel):
    """Observed local ToolArtifact file identity; bytes are not archived here."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    status: Literal["present", "missing", "not_file", "outside_root", "unreadable", "unsupported_uri", "changed_during_read"]
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_observation(self):
        complete = self.sha256 is not None and self.size_bytes is not None
        if (self.status == "present") != complete or (not complete and (self.sha256 is not None or self.size_bytes is not None)):
            raise ValueError("Only a present local file observation carries both SHA-256 and size")
        return self


def _observe_local_path(path_value: str, roots: Sequence[Path]) -> tuple[str, str | None, int | None]:
    """Observe one local path only when an explicit root permits it."""
    if "://" in path_value:
        return "unsupported_uri", None, None
    try:
        path = Path(path_value).resolve()
        if not any(path == root or root in path.parents for root in roots):
            return "outside_root", None, None
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            return "not_file", None, None
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            after_read = os.fstat(stream.fileno())
        after = path.stat()
        def fingerprint(value):
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if len({fingerprint(item) for item in (before, opened, after_read, after)}) != 1:
            return "changed_during_read", None, None
        return "present", digest, after.st_size
    except FileNotFoundError:
        return "missing", None, None
    except (OSError, ValueError) as exc:
        LOGGER.warning("framework_local_artifact_observation_failed", extra={
            "error_type": type(exc).__name__})
        return "unreadable", None, None


def _observe_local_tool_artifact(artifact, artifact_root: Path) -> FrameworkLocalFileReference:
    """Read local facts, separately from PostgreSQL MVCC and object archives."""
    status, digest, size = _observe_local_path(artifact.path, (artifact_root,))
    return FrameworkLocalFileReference(artifact_id=artifact.artifact_id, path=artifact.path,
        status=status, sha256=digest, size_bytes=size)


def _runner_artifact_reference(
    item: Mapping[str, object], *, source_kind: Literal["server_state", "runner_journal"],
    source_path: Path, runner_id: str | None, task_id: str | None, local_roots: Sequence[Path],
) -> FrameworkRunnerArtifactReference:
    artifact_id = str(item.get("artifact_id") or item.get("id") or "").strip()
    if not artifact_id:
        raise BackupClosureError("Runner artifact reference is missing artifact_id")
    metadata = item.get("metadata") if isinstance(item.get("metadata"), Mapping) else {}
    raw_uri = item.get("uri") or item.get("url") or item.get("path")
    uri = str(raw_uri).strip() if raw_uri is not None and str(raw_uri).strip() else None
    raw_local_path = metadata.get("local_path") or item.get("local_path")
    local_path = str(raw_local_path).strip() if raw_local_path is not None and str(raw_local_path).strip() else None
    if local_path is None and uri is not None and "://" not in uri and not uri.startswith("/api/"):
        local_path = uri
    storage_uri = uri if uri is not None and uri.startswith("rustfs://") else None

    declared_digest = metadata.get("sha256") or item.get("sha256")
    declared_size = metadata.get("size_bytes") if "size_bytes" in metadata else item.get("size_bytes")
    digest = (declared_digest if isinstance(declared_digest, str) and len(declared_digest) == 64
        and all(char in "0123456789abcdef" for char in declared_digest) else None)
    size = declared_size if isinstance(declared_size, int) and not isinstance(declared_size, bool) and declared_size >= 0 else None
    status: str
    if local_path is not None:
        if local_roots:
            status, observed_digest, observed_size = _observe_local_path(local_path, local_roots)
            if status == "present":
                if (digest is not None and digest != observed_digest) or (size is not None and size != observed_size):
                    status, digest, size = "changed_during_read", None, None
                else:
                    digest, size = observed_digest, observed_size
        else:
            status = "unobserved"
    elif storage_uri is not None:
        status = "declared"
    else:
        status = "unobserved"
    return FrameworkRunnerArtifactReference(
        source_kind=source_kind, source_path=str(source_path), runner_id=runner_id,
        task_id=task_id, artifact_id=artifact_id, uri=uri, storage_uri=storage_uri,
        local_path=local_path, status=status, sha256=digest, size_bytes=size)


def _runner_artifact_candidates(value: object) -> tuple[Mapping[str, object], ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or any(not isinstance(item, Mapping) for item in value):
        raise BackupClosureError("Runner artifact collection must contain objects")
    return tuple(value)


def _read_runner_state_artifacts(path: Path, local_roots: Sequence[Path]) -> tuple[FrameworkRunnerArtifactReference, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        LOGGER.error("framework_runner_state_reference_read_failed", extra={"error_type": type(exc).__name__})
        raise BackupClosureError("Runner state reference file could not be read safely") from None
    if not isinstance(raw, Mapping):
        raise BackupClosureError("Runner state reference file must contain an object")
    if raw.get("schema_version", 1) != 1:
        raise BackupClosureError("Unsupported Runner state reference schema")
    runner_by_task = {
        str(task.get("task_id")): str(task.get("assigned_runner_id"))
        for task in _runner_artifact_candidates(raw.get("tasks"))
        if task.get("task_id") and task.get("assigned_runner_id")
    }
    candidates: list[tuple[Mapping[str, object], str | None, str | None]] = []
    for item in _runner_artifact_candidates(raw.get("artifacts")):
        candidates.append((item, str(item.get("runner_id")) if item.get("runner_id") else None,
            str(item.get("task_id")) if item.get("task_id") else None))
    for task in _runner_artifact_candidates(raw.get("tasks")):
        task_id = str(task.get("task_id")) if task.get("task_id") else None
        runner_id = str(task.get("assigned_runner_id")) if task.get("assigned_runner_id") else None
        runner_id = runner_id or (runner_by_task.get(task_id) if task_id else None)
        candidates.extend((item, runner_id or (str(item.get("runner_id")) if item.get("runner_id") else None), task_id)
            for item in _runner_artifact_candidates(task.get("artifacts")))
    return _dedupe_runner_artifact_references(
        _runner_artifact_reference(item, source_kind="server_state", source_path=path,
            runner_id=runner_id, task_id=task_id, local_roots=local_roots)
        for item, runner_id, task_id in candidates)


def _runner_journal_rows(path: Path, purpose: Literal["reference", "reconciliation"]) -> tuple[str | None, list[sqlite3.Row]]:
    """Use the same literal filename and read-only snapshot rules as the Runner backup."""
    if not path.is_file():
        raise BackupClosureError(f"Runner journal {purpose} file does not exist")
    query = {
        "reference": "SELECT task,payload FROM entries ORDER BY rowid",
        "reconciliation": "SELECT assignment,task,phase FROM entries ORDER BY rowid",
    }[purpose]
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as database:
            database.row_factory = sqlite3.Row
            database.execute("PRAGMA query_only = ON")
            database.execute("BEGIN")
            identity_row = database.execute("SELECT value FROM identity LIMIT 1").fetchone()
            identity = json.loads(identity_row["value"]) if identity_row else []
            runner_id = str(identity[2]) if isinstance(identity, list) and len(identity) >= 3 and identity[2] else None
            return runner_id, database.execute(query).fetchall()
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        LOGGER.error(f"framework_runner_journal_{purpose}_read_failed", extra={"error_type": type(exc).__name__})
        raise BackupClosureError(f"Runner journal {purpose} file could not be read safely") from None


def _read_runner_journal_artifacts(path: Path, local_roots: Sequence[Path]) -> tuple[FrameworkRunnerArtifactReference, ...]:
    runner_id, rows = _runner_journal_rows(path, "reference")
    candidates: list[tuple[Mapping[str, object], str | None]] = []
    for row in rows:
        try:
            task = json.loads(row["task"])
            payload = json.loads(row["payload"]) if row["payload"] is not None else None
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            LOGGER.error("framework_runner_journal_reference_invalid", extra={"error_type": type(exc).__name__})
            raise BackupClosureError("Runner journal contains invalid reference JSON") from None
        if not isinstance(task, Mapping):
            raise BackupClosureError("Runner journal task reference must be an object")
        task_id = str(task.get("task_id")) if task.get("task_id") else None
        candidates.extend((item, task_id) for item in _runner_artifact_candidates(task.get("artifacts")))
        if isinstance(payload, Mapping):
            candidates.extend((item, task_id) for item in _runner_artifact_candidates(payload.get("artifacts")))
    return _dedupe_runner_artifact_references(
        _runner_artifact_reference(item, source_kind="runner_journal", source_path=path,
            runner_id=runner_id, task_id=task_id, local_roots=local_roots)
        for item, task_id in candidates)


def _dedupe_runner_artifact_references(items) -> tuple[FrameworkRunnerArtifactReference, ...]:
    collected: dict[tuple[str, str, str], FrameworkRunnerArtifactReference] = {}
    for item in items:
        key = (item.source_kind, item.source_path, item.artifact_id)
        previous = collected.get(key)
        if previous is not None and previous != item:
            raise BackupClosureError("Runner artifact identity differs across durable records")
        collected[key] = item
    return tuple(sorted(collected.values(), key=lambda item: (item.source_kind, item.source_path, item.artifact_id)))


def capture_runner_artifact_references(
    *, state_paths: Sequence[str | Path] = (), journal_paths: Sequence[str | Path] = (),
    local_roots: Sequence[str | Path] = (),
) -> tuple[FrameworkRunnerArtifactReference, ...]:
    """Read explicit Runner files while leaving their JSON/SQLite bodies private."""
    roots = tuple(Path(value).expanduser().resolve() for value in local_roots)
    references = [
        item for value in state_paths
        for item in _read_runner_state_artifacts(Path(value).expanduser().resolve(), roots)
    ]
    references.extend(
        item for value in journal_paths
        for item in _read_runner_journal_artifacts(Path(value).expanduser().resolve(), roots)
    )
    return _dedupe_runner_artifact_references(references)


_RUNNER_JOURNAL_PHASES = {
    "queued", "executing", "executed", "uploading", "uploading_idempotent",
    "report_ready", "review", "conflict",
}


def _runner_state_retention_references(path: Path) -> tuple[FrameworkRunnerReconciliationReference, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        LOGGER.error("framework_runner_state_reconciliation_read_failed", extra={"error_type": type(exc).__name__})
        raise BackupClosureError("Runner state reconciliation file could not be read safely") from None
    if not isinstance(raw, Mapping) or raw.get("schema_version", 1) != 1:
        raise BackupClosureError("Unsupported Runner state reconciliation schema")
    references = []
    for task in _runner_artifact_candidates(raw.get("tasks")):
        task_id = str(task.get("task_id") or "").strip()
        if not task_id:
            raise BackupClosureError("Runner state task is missing task_id")
        metadata = task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}
        assignment = metadata.get("assignment_id")
        assignment_id = str(assignment).strip() if assignment else None
        runner = task.get("assigned_runner_id")
        runner_id = str(runner).strip() if runner else None
        server_status = str(task.get("status") or "").strip().lower()
        if server_status in {"completed", "failed", "cancelled"}:
            status, reason = "completed", "server_terminal"
        elif server_status in {"queued", "assigned", "running", "recovery_required", "unknown",
                               "unknown_effect", "reconciliation_required"}:
            status, reason = "unknown", "server_non_terminal"
        else:
            status, reason = "drifted", "server_status_invalid"
        references.append(FrameworkRunnerReconciliationReference(
            source_kind="server_state", source_path=str(path), runner_id=runner_id,
            task_id=task_id, assignment_id=assignment_id, server_status=server_status or None,
            status=status, reason_code=reason))
    return tuple(references)


def _runner_journal_retention_references(path: Path) -> tuple[FrameworkRunnerReconciliationReference, ...]:
    runner_id, rows = _runner_journal_rows(path, "reconciliation")
    references = []
    for row in rows:
        try:
            task = json.loads(row["task"])
        except (TypeError, ValueError, json.JSONDecodeError):
            raise BackupClosureError("Runner journal task cannot be decoded safely") from None
        if not isinstance(task, Mapping):
            raise BackupClosureError("Runner journal task must be an object")
        task_id = str(task.get("task_id") or "").strip()
        metadata = task.get("metadata") if isinstance(task.get("metadata"), Mapping) else {}
        assignment = metadata.get("assignment_id")
        assignment_id = str(assignment).strip() if assignment else None
        phase = str(row["phase"] or "").strip()
        if not task_id or not assignment_id or assignment_id != str(row["assignment"]):
            status, reason = "drifted", "journal_identity_drift"
        elif phase == "conflict":
            status, reason = "drifted", "journal_conflict"
        elif phase not in _RUNNER_JOURNAL_PHASES:
            status, reason = "drifted", "journal_phase_invalid"
        else:
            status, reason = "unknown", "journal_unacknowledged"
        if not task_id:
            raise BackupClosureError("Runner journal task is missing task_id")
        references.append(FrameworkRunnerReconciliationReference(
            source_kind="runner_journal", source_path=str(path), runner_id=runner_id,
            task_id=task_id, assignment_id=assignment_id, journal_phase=phase or None,
            status=status, reason_code=reason))
    return tuple(references)


def capture_runner_reconciliation_references(
    *, state_paths: Sequence[str | Path] = (), journal_paths: Sequence[str | Path] = (),
) -> tuple[FrameworkRunnerReconciliationReference, ...]:
    """Read Runner identities/statuses without exporting private state bodies."""
    references = [item for value in state_paths
        for item in _runner_state_retention_references(Path(value).expanduser().resolve())]
    references.extend(item for value in journal_paths
        for item in _runner_journal_retention_references(Path(value).expanduser().resolve()))
    return tuple(sorted(references, key=lambda item: (
        item.source_kind, item.source_path, item.task_id, item.assignment_id or "")))


class FrameworkGenerationObjectReference(BaseModel):
    """Durable case-generation object identity without generation response bodies."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["group_scope", "task_response", "task_receipt", "retry_response"]
    source_id: str = Field(min_length=1)
    storage_uri: str = Field(pattern=r"^rustfs://[^/]+/.+")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1, strict=True)


class FrameworkRunnerArtifactReference(BaseModel):
    """Runner artifact identity without copying Runner state or journal bodies."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["server_state", "runner_journal"]
    source_path: str = Field(min_length=1)
    runner_id: str | None = Field(default=None, min_length=1)
    task_id: str | None = Field(default=None, min_length=1)
    artifact_id: str = Field(min_length=1)
    uri: str | None = Field(default=None, min_length=1)
    storage_uri: str | None = Field(default=None, pattern=r"^rustfs://[^/]+/.+")
    local_path: str | None = Field(default=None, min_length=1)
    status: Literal["declared", "unobserved", "present", "missing", "not_file", "outside_root",
        "unreadable", "unsupported_uri", "changed_during_read"]
    sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    size_bytes: int | None = Field(default=None, ge=0, strict=True)

    @model_validator(mode="after")
    def validate_reference(self):
        if self.uri is None and self.local_path is None:
            raise ValueError("Runner artifact reference requires a URI or local path")
        if self.storage_uri is not None and self.uri != self.storage_uri:
            raise ValueError("Runner storage URI must match its declared URI")
        complete = self.sha256 is not None and self.size_bytes is not None
        if self.status == "present" and (self.local_path is None or not complete):
            raise ValueError("Present Runner local artifact must carry SHA-256 and size")
        if not complete and (self.sha256 is not None or self.size_bytes is not None):
            raise ValueError("Runner artifact digest and size must be provided together")
        if self.status == "declared" and self.storage_uri is None:
            raise ValueError("Declared Runner artifact must carry a RustFS URI")
        return self


class FrameworkTaskRetentionReference(BaseModel):
    """Non-secret task facts needed to keep pending/recovery work retained."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: str = Field(min_length=1)
    result_status: str | None = Field(default=None, min_length=1)
    session_id: str = Field(min_length=1)
    binding_id: str = Field(min_length=1)
    parent_task_id: str | None = Field(default=None, min_length=1)
    reference_id: str | None = Field(default=None, min_length=1)
    updated_at: datetime


class FrameworkUnboundTaskReference(BaseModel):
    """Original queue identity without a fabricated RuntimeBinding or request body."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    status: str = Field(min_length=1)
    result_status: str | None = Field(default=None, min_length=1)
    session_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)
    attempt_no: int = Field(ge=0, strict=True)
    updated_at: datetime
    session_status: str | None
    pending_turn_matches: bool | None


class FrameworkToolJobRetentionReference(BaseModel):
    """Job state and same-session approval links, without inputs or outputs."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_job_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)
    tool_key: str = Field(min_length=1)
    status: str = Field(min_length=1)
    attempt: int = Field(ge=0, strict=True)
    updated_at: datetime
    started_at: datetime | None
    session_status: str | None
    approval_ids: tuple[str, ...]


class FrameworkModelCallRetentionReference(BaseModel):
    """Original model attempt state without requests, tokens or response bodies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner_task_id: str = Field(min_length=1)
    phase: Literal["ready", "invoking", "completed", "unknown"]
    created_at: datetime
    started_at: datetime | None = None
    settled_at: datetime | None = None


class FrameworkApprovalRetentionReference(BaseModel):
    """Non-secret approval/journal facts needed to retain pending decisions."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    binding_id: str | None = Field(default=None, min_length=1)
    status: str = Field(min_length=1)
    journal_state: str | None = Field(default=None, min_length=1)
    journal_application_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    journal_applied_at: datetime | None = Field(default=None, exclude_if=lambda value: value is None)
    created_at: datetime
    resolved_at: datetime | None = None


class FrameworkResourceCleanupRetentionReference(BaseModel):
    """Redacted cleanup receipt facts needed to retain uncertain effects."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    resource_id: str | None = Field(default=None, min_length=1)
    resource_type: str | None = Field(default=None, min_length=1)
    external_resource_id: str | None = Field(default=None, min_length=1)
    allocation_id: str | None = Field(default=None, min_length=1)
    status: str = Field(min_length=1)
    reconciliation_status: Literal["completed", "unknown", "drifted"]
    attempts: int = Field(ge=0, strict=True)
    updated_at: datetime
    completed_at: datetime | None = None


class FrameworkResourceCleanupQueryRetentionReference(BaseModel):
    """Redacted cleanup target-query journal facts."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    query_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    status: Literal["pending", "recorded"]
    requested_at: datetime
    recorded_at: datetime | None = None


class FrameworkResourceAllocationRetentionReference(BaseModel):
    """Redacted allocation intent facts; lease payloads are never exported."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    allocation_id: str = Field(min_length=1)
    resource_id: str | None = Field(default=None, min_length=1)
    resource_type: str | None = Field(default=None, min_length=1)
    external_resource_id: str | None = Field(default=None, min_length=1)
    state: Literal["unbound", "bound"]
    created_at: datetime
    bound_at: datetime | None = None


class FrameworkRunnerReconciliationReference(BaseModel):
    """Runner task identity/status without journal or result payload bodies."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["server_state", "runner_journal"]
    source_path: str = Field(min_length=1)
    runner_id: str | None = Field(default=None, min_length=1)
    task_id: str = Field(min_length=1)
    assignment_id: str | None = Field(default=None, min_length=1)
    journal_phase: str | None = Field(default=None, min_length=1)
    server_status: str | None = Field(default=None, min_length=1)
    status: Literal["completed", "unknown", "drifted"]
    reason_code: str = Field(min_length=1)


def runner_references_requiring_preservation(references):
    return tuple(item for item in references if item.status in {"unknown", "drifted"})


class FrameworkMemoryRetentionReference(BaseModel):
    """Redacted Memory derived-operation facts needed to retain unknown effects."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["embedding_operation", "vector_replica", "vector_query", "vector_repair"]
    operation_id: str = Field(min_length=1)
    entry_id: str | None = Field(default=None, min_length=1)
    memory_id: str = Field(min_length=1)
    status: str = Field(min_length=1)
    requested_at: datetime | None = None
    recorded_at: datetime | None = None


class FrameworkDatabaseBackupInventory(BaseModel):
    """Private reference facts for one configured table family, not all tenants."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1, 2, 3, 4, 5, 6, 7, 8] = 1
    source_database: str
    checkpoint_schema: str
    observed_at: datetime
    # pg_current_snapshot observation; not an exported pg_dump --snapshot token.
    database_snapshot: str
    postgres_snapshot_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    source_tables: dict[str, str]
    table_presence: dict[str, bool]
    session_ids: tuple[str, ...]
    runtime_bindings: tuple[RuntimeBinding, ...]
    artifact_sessions: dict[str, tuple[str, ...]]
    checkpoint_scopes: tuple[FrameworkCheckpointInventory, ...]
    model_evidence_objects: tuple[FrameworkBackupObjectReference, ...]
    tool_artifact_references: tuple[FrameworkBackupArtifactReference, ...]
    api_document_references: tuple[FrameworkApiDocumentAssetReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    document_operation_references: tuple[FrameworkDocumentOperationObjectReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    generation_object_references: tuple[FrameworkGenerationObjectReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    local_file_references: tuple[FrameworkLocalFileReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    runner_artifact_references: tuple[FrameworkRunnerArtifactReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    task_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    task_references: tuple[FrameworkTaskRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    model_call_activity_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    model_call_references: tuple[FrameworkModelCallRetentionReference, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    approval_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    approval_application_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    approval_references: tuple[FrameworkApprovalRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    resource_cleanup_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    resource_cleanup_references: tuple[FrameworkResourceCleanupRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    resource_cleanup_query_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    resource_cleanup_query_references: tuple[FrameworkResourceCleanupQueryRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    resource_allocation_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    resource_allocation_references: tuple[FrameworkResourceAllocationRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    runner_reconciliation_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    runner_reconciliation_references: tuple[FrameworkRunnerReconciliationReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)
    memory_activity_captured: bool = Field(default=False, exclude_if=lambda value: not value)
    memory_references: tuple[FrameworkMemoryRetentionReference, ...] = Field(
        default=(), exclude_if=lambda value: not value)

    unbound_task_references: tuple[FrameworkUnboundTaskReference, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    tool_job_references: tuple[FrameworkToolJobRetentionReference, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_work_activity(self):
        tasks, jobs = self.unbound_task_references, self.tool_job_references
        if self.schema_version < 7:
            if tasks is not None or jobs is not None:
                raise ValueError("Older inventory versions have no unbound task or ToolJob contract")
            return self
        if tasks is None or jobs is None or not {"agent_task", "session", "approval", "tool_job"} <= self.table_presence.keys():
            raise ValueError("Inventory requires explicit task, session, approval and ToolJob observations")
        if (self.task_activity_captured != self.table_presence["agent_task"]
                or self.approval_activity_captured != self.table_presence["approval"]
                or (not self.task_activity_captured and (tasks or self.task_references))
                or (not self.approval_activity_captured and self.approval_references)
                or (not self.table_presence["tool_job"] and jobs)):
            raise ValueError("Inventory work references differ from their table coverage")
        task_ids = [item.task_id for item in (*self.task_references, *tasks)]
        if len(set(task_ids)) != len(task_ids) or len({item.tool_job_id for item in jobs}) != len(jobs):
            raise ValueError("Inventory contains duplicate task or ToolJob identities")
        approvals = {item.approval_id: item.session_id for item in self.approval_references}
        linked = set()
        if len(approvals) != len(self.approval_references):
            raise ValueError("Inventory contains duplicate approval identities")
        for job in jobs:
            for approval_id in job.approval_ids:
                if approval_id in linked or approvals.get(approval_id) != job.session_id:
                    raise ValueError("Inventory ToolJob approval link is ambiguous or outside its session")
                linked.add(approval_id)
        return self

    @model_validator(mode="after")
    def validate_snapshot_provenance(self):
        model_fields = self.model_call_activity_captured, self.model_call_references
        if self.schema_version >= 3:
            if any(value is None for value in model_fields):
                raise ValueError("Inventory requires explicit model-call activity capture and references")
            identities=[(value.binding_id,value.attempt_id) for value in self.model_call_references]
            if len(identities)!=len(set(identities)):
                raise ValueError("Inventory contains duplicate model-call identities")
            if not self.model_call_activity_captured and self.model_call_references:
                raise ValueError("Uncaptured model-call activity cannot contain references")
        elif any(value is not None for value in model_fields):
            raise ValueError("Older inventory versions have no model-call activity contract")
        if self.schema_version >= 5:
            if self.approval_application_captured is None or any(
                value.journal_application_captured is None for value in self.approval_references):
                raise ValueError("Inventory requires explicit approval application observation")
            if any(value.journal_application_captured != self.approval_application_captured
                for value in self.approval_references):
                raise ValueError("Inventory approval application coverage differs from its references")
            if any(value.journal_applied_at is not None and (
                not value.journal_application_captured or value.journal_state != "delivered")
                for value in self.approval_references):
                raise ValueError("Inventory approval application timestamp lacks captured delivery")
        elif self.approval_application_captured is not None or any(
            value.journal_application_captured is not None or value.journal_applied_at is not None
            for value in self.approval_references):
            raise ValueError("Older inventory versions have no approval application contract")
        if self.schema_version in {2,4,6,8} and self.postgres_snapshot_id is None:
            raise ValueError("Inventory requires its PostgreSQL exported snapshot identity")
        if self.schema_version in {1,3,5,7} and self.postgres_snapshot_id is not None:
            raise ValueError("Inventory observation has no exported snapshot provenance contract")
        return self


def _approval_retention_reference(row, bindings, *, journal_captured, table):
    """Check the identities used by approval submission before dropping private fields."""
    binding_id = row["binding_id"]
    if journal_captured and (binding_id is not None or row["declared_binding"] is not None or row["native_identity"]):
        binding = bindings.get(binding_id)
        # FrameworkApprovalJournal.assert_business_link also accepts the early
        # link format without a business call ID or native metadata.
        declaration_required = row["native_identity"] or row["declared_binding"] is not None
        if (binding is None or binding.session_id != row["session_id"] or binding.turn_id != row["approval_turn"]
                or row["link_binding"] != binding_id or row["link_approval"] != row["id"]
                or (declaration_required and row["declared_binding"] != binding_id)):
            LOGGER.error("framework_inventory_binding_mismatch", extra={
                "approval_id": row["id"], "schema_relation": table})
            raise BackupClosureError("Database inventory approval binding differs from its link or durable owner")
    return FrameworkApprovalRetentionReference(
        approval_id=str(row["id"]), session_id=str(row["session_id"]), binding_id=binding_id,
        status=str(row["status"]), journal_state=row["journal_state"], created_at=row["created_at"],
        journal_application_captured=journal_captured, journal_applied_at=row["journal_applied_at"],
        resolved_at=row["resolved_at"])


def _cleanup_retention_status(row):
    """Check the SQL postimage and original target before redacting private fields."""
    try:
        if row["resource_type"] == "docker" and row["allocation_id"] and row["status"] == "completed":
            if (not isinstance(row["intent"], dict) or not row["container_id"]
                    or not row["lease_namespace"] or row["bound_at"] is None):
                return "unknown"
            lease = ExpiredResourceLease.from_payload({**row["intent"], "external_resource_id": row["container_id"]})
            result = reconcile_cleanup_receipt(row["task_id"], lease, row, namespace=row["lease_namespace"])
            if result.status != "completed":
                return result.status
            # A pre-proof receipt remains readable but cannot clear a hold.
            return "completed" if "result_commit" in row["record"] else "unknown"
        validate_cleanup_result_commit(row)
    except (TypeError, ValueError):
        return "drifted"
    if row["status"] in {"completed", "skipped"}:
        return "completed"
    return "unknown" if row["status"] in {"running", "failed"} else "drifted"


def _read_work_inventory(cur, inventory: FrameworkDatabaseBackupInventory) -> FrameworkDatabaseBackupInventory:
    """Observe legacy work on the inventory cursor, before the dump exporter releases its snapshot."""
    tables, presence = inventory.source_tables, inventory.table_presence
    sessions, approvals = {}, {}
    tasks, jobs = [], []
    if presence["session"]:
        cur.execute(sql.SQL("SELECT id,status,metadata->'pending_turn'->>'turn_id' AS pending_turn_id FROM {}")
            .format(sql.Identifier(tables["session"])))
        sessions = {row["id"]: row for row in cur.fetchall()}
    if presence["agent_task"]:
        cur.execute(sql.SQL(
            "SELECT id AS task_id,operation,status,result_status,session_id,turn_id,attempt_no,updated_at "
            "FROM {} WHERE runtime_binding IS NULL ORDER BY id"
        ).format(sql.Identifier(tables["agent_task"])))
        for row in cur.fetchall():
            session = sessions.get(row["session_id"])
            tasks.append(FrameworkUnboundTaskReference(**row, session_status=session["status"] if session else None,
                pending_turn_matches=session["pending_turn_id"] == row["turn_id"] if session else None))
    if presence["approval"] and presence["tool_job"]:
        cur.execute(sql.SQL(
            "SELECT id,session_id,metadata->>'tool_job_id' AS job_id FROM {} "
            "WHERE jsonb_typeof(metadata->'tool_job_id')='string' ORDER BY id"
        ).format(sql.Identifier(tables["approval"])))
        for row in cur.fetchall():
            approvals.setdefault((row["session_id"], row["job_id"]), []).append(row["id"])
    if presence["tool_job"]:
        cur.execute(sql.SQL(
            "SELECT id AS tool_job_id,session_id,turn_id,tool_key,status,attempt,updated_at,started_at "
            "FROM {} ORDER BY id"
        ).format(sql.Identifier(tables["tool_job"])))
        for row in cur.fetchall():
            session = sessions.get(row["session_id"])
            jobs.append(FrameworkToolJobRetentionReference(**row, session_status=session["status"] if session else None,
                approval_ids=tuple(approvals.get((row["session_id"], row["tool_job_id"]), ()))))
    result = FrameworkDatabaseBackupInventory.model_validate(inventory.model_copy(update={
        "schema_version": 7, "unbound_task_references": tuple(tasks), "tool_job_references": tuple(jobs)}))
    LOGGER.info("framework_inventory_work_observed", extra={"unbound_task_count": len(tasks),
        "tool_job_count": len(jobs), "tool_job_captured": presence["tool_job"]})
    return result


def _read_database_backup_inventory(settings, cur, *, runner_state_paths: Sequence[str | Path] = (),
    runner_journal_paths: Sequence[str | Path] = (), runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False) -> FrameworkDatabaseBackupInventory:
    db = settings.database
    schema = _table_name(settings.deep_agents.checkpoint_schema)
    tables = {
        "session": _table_name(db.postgres_session_table),
        "agent_task": _table_name(db.postgres_agent_task_table),
        "approval": _table_name(db.postgres_approval_table),
        "approval_interrupt": _table_name(db.postgres_agent_task_table + "_interrupt"),
        "approval_decision": _table_name(db.postgres_agent_task_table + "_decision"),
        "resource_cleanup": _table_name(db.postgres_resource_cleanup_table),
        "resource_cleanup_query": derived_postgres_table(
            postgres_relation_sql((db.postgres_resource_cleanup_table,)), "query"),
        "resource_allocation": _table_name(db.postgres_resource_allocation_table),
        "memory": _table_name(db.postgres_memory_table),
        "memory_embedding_operations": derived_postgres_table(
            postgres_relation_sql((db.postgres_memory_table,)), "emb_ops"),
        "memory_vector_replicas": derived_postgres_table(
            postgres_relation_sql((db.postgres_memory_table,)), "vec_replicas"),
        "memory_vector_queries": derived_postgres_table(
            postgres_relation_sql((db.postgres_memory_table,)), "vec_queries"),
        "memory_vector_repairs": derived_postgres_table(
            postgres_relation_sql((db.postgres_memory_table,)), "vec_repairs"),
        "runtime_binding": _table_name(runtime_owner_table(settings)),
        "model_call": _table_name(db.postgres_agent_task_table + "_model_call"),
        "model_upload": _table_name(db.postgres_agent_task_table + "_model_upload"),
        "tool_artifact": _table_name(db.postgres_tool_artifact_table),
        "api_doc": _table_name(db.postgres_api_doc_table),
        "api_doc_versions": _table_name(db.postgres_api_doc_table + "_versions"),
        "api_doc_assets": _table_name(db.postgres_api_doc_table + "_assets"),
        "api_doc_submissions": _table_name(db.postgres_api_doc_table + "_submissions"),
        "generation_groups": _table_name(db.postgres_api_doc_table + "_case_gen_groups"),
        "generation_tasks": _table_name(db.postgres_api_doc_table + "_case_gen_tasks"),
        "generation_retries": _table_name(db.postgres_api_doc_table + "_case_gen_retries"),
        "document_impact_calls": _table_name(db.postgres_api_doc_table + "_impact_calls"),
        "document_impact_response_checks": _table_name(db.postgres_api_doc_table + "_impact_response_checks"),
        "document_impact_manifests": _table_name(db.postgres_api_doc_table + "_impact_manifests"),
        "document_impact_reasoning_plans": _table_name(db.postgres_api_doc_table + "_impact_reasoning_plans"),
        **{f"document_{operation}_{kind}": _table_name(db.postgres_api_doc_table + f"_{operation}_{kind}")
            for operation in ("parse", "diff", "impact") for kind in ("tasks", "snapshots")},
        **{name: schema + "." + name for name in ("checkpoints", "checkpoint_blobs", "checkpoint_writes")},
    }
    if include_work_activity:
        tables["tool_job"] = _table_name(db.postgres_tool_job_table)
    cur.execute("SELECT current_database() AS database,current_timestamp AS observed_at, "
        "pg_current_snapshot()::text AS snapshot")
    point = dict(cur.fetchone())
    presence = {}
    for label, table in tables.items():
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (table,))
        presence[label] = cur.fetchone()["present"]
    sessions, bindings = (), {}
    task_references = []
    approval_references = []
    resource_cleanup_references = []
    resource_cleanup_query_references = []
    resource_allocation_references = []
    memory_references = []
    if presence["session"]:
        cur.execute(sql.SQL("SELECT id FROM {} ORDER BY id").format(sql.Identifier(tables["session"])))
        sessions = tuple(str(row["id"]) for row in cur.fetchall())
    if presence["runtime_binding"]:
        # Never select owner tokens, epochs, leases or worker authority.
        cur.execute(sql.SQL("SELECT binding_id,session_id,turn_id,thread_id,runtime_binding FROM {} ORDER BY binding_id")
            .format(sql.Identifier(tables["runtime_binding"])))
        for row in cur.fetchall():
            binding = RuntimeBinding.model_validate(row["runtime_binding"])
            if (binding.binding_id, binding.session_id, binding.turn_id, binding.thread_id) != (
                row["binding_id"], row["session_id"], row["turn_id"], row["thread_id"]):
                LOGGER.error("framework_inventory_binding_mismatch", extra={
                    "binding_id": row["binding_id"], "schema_relation": tables["runtime_binding"]})
                raise BackupClosureError("Database inventory runtime binding identity differs from its row")
            bindings[binding.binding_id] = binding
    if presence["agent_task"]:
        cur.execute(sql.SQL(
            "SELECT id,operation,status,result_status,session_id,turn_id,runtime_binding,parent_task_id,reference_id,updated_at "
            "FROM {} WHERE runtime_binding IS NOT NULL ORDER BY id"
        ).format(sql.Identifier(tables["agent_task"])))
        for row in cur.fetchall():
            binding = RuntimeBinding.model_validate(row["runtime_binding"])
            binding_id = binding.binding_id
            # Like command admission and owner verification, compare the complete
            # frozen binding before reducing this task to its retention reference.
            if (row["session_id"], row["turn_id"], bindings.get(binding_id)) != (
                binding.session_id, binding.turn_id, binding):
                LOGGER.error("framework_inventory_binding_mismatch", extra={
                    "binding_id": binding_id, "task_id": row["id"], "schema_relation": tables["agent_task"]})
                raise BackupClosureError("Database inventory task binding differs from its row or durable owner")
            task_references.append(FrameworkTaskRetentionReference(
                task_id=str(row["id"]), operation=str(row["operation"]), status=str(row["status"]),
                result_status=row["result_status"], session_id=str(row["session_id"]),
                binding_id=binding_id, parent_task_id=row["parent_task_id"],
                reference_id=row["reference_id"], updated_at=row["updated_at"],
            ))
    approval_journal_captured = all(presence[key] for key in ("approval", "approval_interrupt", "approval_decision"))
    if presence["approval"]:
        if approval_journal_captured:
            cur.execute(sql.SQL(
                "SELECT approval.id,approval.session_id,link.binding_id,approval.status,"
                "approval.metadata->'framework_binding_id' AS declared_binding,approval.metadata->'turn_id' AS approval_turn,"
                "(link.link->>'business_call_id' IS NOT NULL OR approval.metadata->>'framework_native_identity' IS NOT NULL) "
                "AS native_identity,"
                "link.link->'binding_id' AS link_binding,link.link->'approval_id' AS link_approval,"
                "decision.state AS journal_state,decision.applied_at AS journal_applied_at,approval.created_at,approval.resolved_at "
                "FROM {} approval "
                "LEFT JOIN {} link ON link.approval_id=approval.id "
                "LEFT JOIN {} decision ON decision.approval_id=approval.id "
                "ORDER BY approval.id"
            ).format(sql.Identifier(tables["approval"]), sql.Identifier(tables["approval_interrupt"]),
                sql.Identifier(tables["approval_decision"])))
        else:
            cur.execute(sql.SQL(
                "SELECT id,session_id,NULL::text AS binding_id,status,NULL::text AS journal_state,"
                "NULL::timestamptz AS journal_applied_at,created_at,resolved_at "
                "FROM {} ORDER BY id"
            ).format(sql.Identifier(tables["approval"])))
        approval_references.extend(_approval_retention_reference(row, bindings,
            journal_captured=approval_journal_captured, table=tables["approval"]) for row in cur.fetchall())
    if presence["resource_cleanup"]:
        # One snapshot, no adapter calls. The lease and result proof stay local.
        join = sql.SQL("")
        target = sql.SQL("NULL AS intent, NULL AS container_id, NULL AS lease_namespace, NULL AS bound_at")
        if presence["resource_allocation"]:
            join = sql.SQL(" LEFT JOIN {} a ON a.allocation_id = r.record->>'allocation_id'").format(
                sql.Identifier(tables["resource_allocation"]))
            target = sql.SQL("a.lease_record AS intent, a.container_id, a.lease_namespace, a.bound_at")
        cur.execute(sql.SQL(
            "SELECT r.*,to_jsonb(r) AS original,{},"
            "r.record->>'resource_id' AS resource_id,r.record->>'resource_type' AS resource_type,"
            "r.record->>'external_resource_id' AS external_resource_id,r.record->>'allocation_id' AS allocation_id "
            "FROM {} r{} ORDER BY r.task_id"
        ).format(target, sql.Identifier(tables["resource_cleanup"]), join))
        for row in cur.fetchall():
            raw_status = str(row["status"] or "")
            reconciliation_status = _cleanup_retention_status(row)
            if reconciliation_status == "drifted":
                LOGGER.warning("framework_inventory_cleanup_drifted", extra={
                    "schema_relation": tables["resource_cleanup"], "resource_type": row["resource_type"]})
            resource_cleanup_references.append(FrameworkResourceCleanupRetentionReference(
                task_id=str(row["task_id"]), resource_id=row["resource_id"],
                resource_type=row["resource_type"], external_resource_id=row["external_resource_id"],
                allocation_id=row["allocation_id"], status=raw_status,
                reconciliation_status=reconciliation_status, attempts=row["attempts"],
                updated_at=row["updated_at"], completed_at=row["completed_at"],
            ))
    if presence["resource_cleanup_query"]:
        cur.execute(sql.SQL(
            "SELECT query_id,task_id,requested_at,recorded_at FROM {} ORDER BY sequence"
        ).format(sql.Identifier(tables["resource_cleanup_query"])))
        for row in cur.fetchall():
            resource_cleanup_query_references.append(FrameworkResourceCleanupQueryRetentionReference(
                query_id=str(row["query_id"]), task_id=str(row["task_id"]),
                status="recorded" if row["recorded_at"] is not None else "pending",
                requested_at=row["requested_at"], recorded_at=row["recorded_at"],
            ))
    if presence["resource_allocation"]:
        cur.execute(sql.SQL(
            "SELECT allocation_id,created_at,bound_at,container_id,"
            "lease_record->>'resource_id' AS resource_id,lease_record->>'resource_type' AS resource_type,"
            "COALESCE(container_id,lease_record->>'external_resource_id') AS external_resource_id "
            "FROM {} ORDER BY allocation_id"
        ).format(sql.Identifier(tables["resource_allocation"])))
        for row in cur.fetchall():
            resource_allocation_references.append(FrameworkResourceAllocationRetentionReference(
                allocation_id=str(row["allocation_id"]), resource_id=row["resource_id"],
                resource_type=row["resource_type"], external_resource_id=row["external_resource_id"],
                state="bound" if row["container_id"] else "unbound",
                created_at=row["created_at"], bound_at=row["bound_at"],
            ))
    indexed_memory = sql.Identifier("memory_id")
    request_memory = sql.SQL("record#>>'{request,source_observation,memory_id}'")
    memory_journals = (
        ("memory_embedding_operations", "embedding_operation", "operation_id", "operation_id", indexed_memory, "started_at", "completed_at"),
        ("memory_vector_replicas", "vector_replica", "replica_operation_id", "replica_operation_id", indexed_memory, "intent_at", "verified_at"),
        ("memory_vector_queries", "vector_query", "query_id", "replica_operation_id", request_memory, "requested_at", "recorded_at"),
        ("memory_vector_repairs", "vector_repair", "repair_id", "replica_operation_id", request_memory, "requested_at", "recorded_at"),
    )
    operation_sources = {}
    for label, source_kind, entry_column, operation_column, source_id, requested_field, recorded_field in memory_journals:
        if not presence[label]:
            continue
        cur.execute(sql.SQL(
            "SELECT {} AS entry_id,{} AS operation_id,{} AS memory_id,record->>'memory_id' AS recorded_memory_id,"
            "record->>'status' AS status,"
            "NULLIF(record->>%s,'')::timestamptz AS requested_at,"
            "NULLIF(record->>%s,'')::timestamptz AS recorded_at FROM {} ORDER BY {}"
        ).format(sql.Identifier(entry_column), sql.Identifier(operation_column), source_id,
            sql.Identifier(tables[label]), sql.Identifier(entry_column)),
            (requested_field, recorded_field))
        for row in cur.fetchall():
            # Query and repair share their replica operation. Embedding operations
            # have a separate identity space, even when the textual ID is equal.
            memory_id = row["memory_id"]
            operation = (operation_column, row["operation_id"])
            if (not memory_id or not memory_id.strip() or row["recorded_memory_id"] not in (None, memory_id)
                    or operation_sources.setdefault(operation, memory_id) != memory_id):
                LOGGER.error("framework_inventory_memory_identity_invalid", extra={
                    "schema_relation": tables[label], "operation_id": row["operation_id"]})
                raise BackupClosureError("Memory journal source identity is missing or inconsistent")
            memory_references.append(FrameworkMemoryRetentionReference(
                source_kind=source_kind, operation_id=row["operation_id"], entry_id=row["entry_id"],
                memory_id=memory_id, status=str(row["status"] or "unknown"),
                requested_at=row["requested_at"], recorded_at=row["recorded_at"],
            ))
    # Keep ledger references even if their registration is absent. The
    # inventory records facts, never silently drops unresolved sources.
    model_binding_ids = set(bindings)
    for label in ("model_call", "model_upload"):
        if presence[label]:
            cur.execute(sql.SQL("SELECT DISTINCT binding_id FROM {} ORDER BY binding_id")
                .format(sql.Identifier(tables[label])))
            model_binding_ids.update(str(row["binding_id"]) for row in cur.fetchall())
    model_objects = tuple(item for binding_id in sorted(model_binding_ids)
        for item in _model_evidence_objects(cur, settings, binding_id))
    model_calls=[]
    if presence["model_call"]:
        cur.execute(sql.SQL("SELECT binding_id,attempt_id,record->>'binding_id' AS record_binding_id,"
            "record->'intent'->>'attempt_id' AS record_attempt_id,record->>'owner_task_id' AS owner_task_id,"
            "record->>'phase' AS phase,record->>'created_at' AS created_at,"
            "record->>'started_at' AS started_at,record->>'settled_at' AS settled_at "
            "FROM {} ORDER BY binding_id,attempt_id").format(sql.Identifier(tables["model_call"])))
        for row in cur.fetchall():
            if (row["binding_id"],row["attempt_id"])!=(row["record_binding_id"],row["record_attempt_id"]):
                raise BackupClosureError("Model retention reference differs from its original ledger identity")
            model_calls.append(FrameworkModelCallRetentionReference(**{
                field:row[field] for field in FrameworkModelCallRetentionReference.model_fields}))
    artifacts, artifact_sessions = [], {}
    local_files = {}

    # ArtifactStorageService and ToolRuntime both anchor the configured root
    # at src/, not at Agent_Server/; absolute configuration remains absolute.
    artifact_root = (Path(__file__).resolve().parents[1] / settings.storage.artifact_root_dir).resolve()

    def collect_local_file(artifact):
        if artifact.path.startswith(("rustfs://", "inline://")):
            return
        item = _observe_local_tool_artifact(artifact, artifact_root)
        previous = local_files.get(item.artifact_id)
        if previous is not None and previous != item:
            raise BackupClosureError("Local ToolArtifact identity differs across sessions")
        local_files[item.artifact_id] = item
        LOGGER.info("framework_local_artifact_observed", extra={"artifact_id": item.artifact_id, "status": item.status})

    if presence["tool_artifact"]:
        cur.execute(sql.SQL("SELECT DISTINCT session_id FROM {} ORDER BY session_id")
            .format(sql.Identifier(tables["tool_artifact"])))
        for session_id in [str(row["session_id"]) for row in cur.fetchall()]:
            selected = _tool_artifact_references(cur, settings, session_id)
            artifacts.extend(selected)
            artifact_sessions[session_id] = tuple(item.artifact_id for item in selected)
            for artifact in selected:
                collect_local_file(artifact)

    api_documents = {}

    def add_api_asset(document_id, raw):
        asset = ApiDocumentAsset.model_validate(raw)
        reference = FrameworkApiDocumentAssetReference(
            asset_id=asset.id, document_id=str(document_id), version_id=asset.version_id,
            kind=asset.kind, filename=asset.filename, content_type=asset.content_type,
            storage_uri=asset.storage_uri, sha256=asset.sha256, size_bytes=asset.size_bytes,
            reason=asset.reason)
        previous = api_documents.get(reference.asset_id)
        if previous is not None and previous != reference:
            raise BackupClosureError("API document asset identity differs across current/history records")
        api_documents[reference.asset_id] = reference

    if presence["api_doc"]:
        cur.execute(sql.SQL("SELECT id,record FROM {} ORDER BY id").format(sql.Identifier(tables["api_doc"])))
        for row in cur.fetchall():
            record = ApiDocRecord.model_validate(row["record"])
            for asset in [record.original_asset, *record.derived_assets]:
                if asset is not None:
                    add_api_asset(record.id, asset.model_dump(mode="json"))
    if presence["api_doc_versions"]:
        cur.execute(sql.SQL("SELECT document_id,record FROM {} ORDER BY document_id,version").format(sql.Identifier(tables["api_doc_versions"])))
        for row in cur.fetchall():
            record = ApiDocRecord.model_validate(ApiDocVersionRecord.model_validate(row["record"]).snapshot)
            for asset in [record.original_asset, *record.derived_assets]:
                if asset is not None:
                    add_api_asset(row["document_id"], asset.model_dump(mode="json"))
    if presence["api_doc_assets"]:
        cur.execute(sql.SQL("SELECT document_id,record FROM {} ORDER BY document_id,id").format(sql.Identifier(tables["api_doc_assets"])))
        for row in cur.fetchall():
            add_api_asset(row["document_id"], row["record"])
    if presence["api_doc_submissions"]:
        cur.execute(sql.SQL("SELECT document_id,record FROM {} ORDER BY document_id,request_id").format(sql.Identifier(tables["api_doc_submissions"])))
        for row in cur.fetchall():
            submission = ApiDocSubmission.model_validate(row["record"])
            record = submission.result.document
            for asset in [record.original_asset, *record.derived_assets]:
                if asset is not None:
                    add_api_asset(row["document_id"], asset.model_dump(mode="json"))

    operation_objects = {}

    def collect_operation(operation, source_kind, source_id, value):
        if not isinstance(value, Mapping):
            return
        uri, digest, size = value.get("storage_uri"), value.get("sha256"), value.get("size_bytes")
        if not (isinstance(uri, str) and uri.startswith("rustfs://") and
            isinstance(digest, str) and len(digest) == 64 and isinstance(size, int) and not isinstance(size, bool) and size >= 0):
            return
        item = FrameworkDocumentOperationObjectReference(operation=operation, source_kind=source_kind,
            source_id=str(source_id), storage_uri=uri, sha256=digest, size_bytes=size)
        key = (operation, item.source_kind, item.source_id)
        previous = operation_objects.get(key)
        if previous is not None and previous != item:
            raise BackupClosureError("Document operation asset identity differs across task records")
        operation_objects[key] = item

    for operation in ("parse", "diff", "impact"):
        for source_kind, suffix in (("snapshot", "snapshots"), ("failure_artifact", "tasks")):
            label = f"document_{operation}_{suffix}"
            if not presence.get(label):
                continue
            if source_kind == "snapshot":
                cur.execute(sql.SQL("SELECT id,record FROM {} ORDER BY id").format(sql.Identifier(tables[label])))
                for row in cur.fetchall():
                    record = row["record"] if isinstance(row["record"], Mapping) else {}
                    collect_operation(operation, source_kind, row["id"], record)
            elif operation == "impact":
                cur.execute("SELECT column_name FROM information_schema.columns WHERE table_schema=current_schema() AND table_name=%s",
                    (tables[label],))
                columns = {row["column_name"] for row in cur.fetchall()}
                selected = "id,failure_artifact" + (",input_checkpoint" if "input_checkpoint" in columns else "")
                cur.execute(sql.SQL("SELECT {} FROM {} ORDER BY id").format(
                    sql.SQL(selected), sql.Identifier(tables[label])))
                for row in cur.fetchall():
                    if "input_checkpoint" in columns:
                        input_checkpoint = row["input_checkpoint"] if isinstance(row["input_checkpoint"], Mapping) else {}
                        collect_operation(operation, "input_checkpoint", row["id"], input_checkpoint)
                    failure = row["failure_artifact"] if isinstance(row["failure_artifact"], Mapping) else {}
                    collect_operation(operation, source_kind, row["id"], failure)
            else:
                cur.execute(sql.SQL("SELECT id,failure_artifact FROM {} ORDER BY id").format(sql.Identifier(tables[label])))
                for row in cur.fetchall():
                    failure = row["failure_artifact"] if isinstance(row["failure_artifact"], Mapping) else {}
                    collect_operation(operation, source_kind, row["id"], failure)

    if presence["document_impact_calls"]:
        cur.execute(sql.SQL("SELECT id,record FROM {} ORDER BY id").format(sql.Identifier(tables["document_impact_calls"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            collect_operation("impact", "call_request", row["id"], record.get("request"))
            collect_operation("impact", "call_response", row["id"], record.get("response"))
    if presence["document_impact_response_checks"]:
        cur.execute(sql.SQL("SELECT call_id,validator_version,record FROM {} ORDER BY call_id,validator_version")
            .format(sql.Identifier(tables["document_impact_response_checks"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            source_id = f"{row['call_id']}:{row['validator_version']}"
            collect_operation("impact", "response_result", source_id, record.get("result"))
    if presence["document_impact_manifests"]:
        cur.execute(sql.SQL("SELECT task_id,record FROM {} ORDER BY task_id").format(
            sql.Identifier(tables["document_impact_manifests"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            collect_operation("impact", "manifest", row["task_id"], record)
    if presence["document_impact_reasoning_plans"]:
        cur.execute(sql.SQL("SELECT task_id,record FROM {} ORDER BY task_id").format(
            sql.Identifier(tables["document_impact_reasoning_plans"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            collect_operation("impact", "reasoning_plan", row["task_id"], record)

    generation_objects = {}

    def collect_generation(source_kind, source_id, value):
        if not isinstance(value, Mapping):
            return
        if not isinstance(value.get("storage_uri"), str) or not value["storage_uri"].startswith("rustfs://"):
            return
        generation = GenerationObject.model_validate(value)
        item = FrameworkGenerationObjectReference(source_kind=source_kind, source_id=str(source_id),
            storage_uri=generation.storage_uri, sha256=generation.sha256, size_bytes=generation.size_bytes)
        key = (item.source_kind, item.source_id)
        previous = generation_objects.get(key)
        if previous is not None and previous != item:
            raise BackupClosureError("Case generation object identity differs across task records")
        generation_objects[key] = item

    if presence["generation_groups"]:
        cur.execute(sql.SQL("SELECT id,record FROM {} ORDER BY id").format(sql.Identifier(tables["generation_groups"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            collect_generation("group_scope", row["id"], record.get("scope"))
    if presence["generation_tasks"]:
        cur.execute(sql.SQL("SELECT id,checkpoint FROM {} ORDER BY id").format(sql.Identifier(tables["generation_tasks"])))
        for row in cur.fetchall():
            checkpoint = row["checkpoint"] if isinstance(row["checkpoint"], Mapping) else {}
            collect_generation("task_response", row["id"], checkpoint.get("response"))
            receipt = checkpoint.get("receipt")
            if isinstance(receipt, Mapping):
                collect_generation("task_receipt", row["id"], receipt.get("response"))
    if presence["generation_retries"]:
        cur.execute(sql.SQL("SELECT id,record FROM {} ORDER BY id").format(sql.Identifier(tables["generation_retries"])))
        for row in cur.fetchall():
            record = row["record"] if isinstance(row["record"], Mapping) else {}
            collect_generation("retry_response", row["id"], record.get("response"))

    scopes = {}

    def scope(row):
        key = (str(row["thread_id"]), str(row["checkpoint_ns"]))
        return scopes.setdefault(key, {"checkpoint_parents": {}, "blobs": [], "writes": []})

    if presence["checkpoints"]:
        cur.execute(sql.SQL("SELECT thread_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id FROM {} "
            "ORDER BY thread_id,checkpoint_ns,checkpoint_id").format(sql.Identifier(schema, "checkpoints")))
        for row in cur.fetchall():
            scope(row)["checkpoint_parents"][str(row["checkpoint_id"])] = row["parent_checkpoint_id"]
    if presence["checkpoint_blobs"]:
        cur.execute(sql.SQL("SELECT thread_id,checkpoint_ns,channel,version FROM {} "
            "ORDER BY thread_id,checkpoint_ns,channel,version").format(sql.Identifier(schema, "checkpoint_blobs")))
        for row in cur.fetchall():
            scope(row)["blobs"].append(FrameworkCheckpointBlobInventory(channel=row["channel"], version=row["version"]))
    if presence["checkpoint_writes"]:
        cur.execute(sql.SQL("SELECT thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel,task_path FROM {} "
            "ORDER BY thread_id,checkpoint_ns,checkpoint_id,task_path,task_id,idx")
            .format(sql.Identifier(schema, "checkpoint_writes")))
        for row in cur.fetchall():
            scope(row)["writes"].append(FrameworkCheckpointWriteInventory(checkpoint_id=row["checkpoint_id"],
                task_id=row["task_id"], index=row["idx"], channel=row["channel"], task_path=row["task_path"]))
    by_thread = {binding.thread_id: binding for binding in bindings.values()}
    inventory_scopes = []
    for (thread, namespace), values in sorted(scopes.items()):
        binding = by_thread.get(thread)
        associated = binding is not None and (namespace == binding.checkpoint_namespace
            or namespace.startswith(binding.checkpoint_namespace + "|"))
        inventory_scopes.append(FrameworkCheckpointInventory(thread_id=thread,
            checkpoint_namespace=namespace, binding_id=binding.binding_id if associated else None, **values))
    inventory = FrameworkDatabaseBackupInventory(schema_version=5,source_database=point["database"], checkpoint_schema=schema,
        observed_at=point["observed_at"], database_snapshot=point["snapshot"], source_tables=tables,
        table_presence=presence, session_ids=sessions, runtime_bindings=tuple(bindings.values()),
        artifact_sessions=artifact_sessions, checkpoint_scopes=tuple(inventory_scopes),
        model_evidence_objects=model_objects, tool_artifact_references=tuple(artifacts),
        task_activity_captured=_task_activity_captured(presence), task_references=tuple(task_references),
        model_call_activity_captured=presence["model_call"],model_call_references=tuple(model_calls),
        approval_activity_captured=_approval_activity_captured(presence),
        approval_application_captured=approval_journal_captured,
        approval_references=tuple(approval_references),
        resource_cleanup_activity_captured=_resource_activity_captured(presence, "resource_cleanup"),
        resource_cleanup_references=tuple(resource_cleanup_references),
        resource_cleanup_query_activity_captured=_resource_activity_captured(presence, "resource_cleanup_query"),
        resource_cleanup_query_references=tuple(resource_cleanup_query_references),
        resource_allocation_activity_captured=_resource_activity_captured(presence, "resource_allocation"),
        resource_allocation_references=tuple(resource_allocation_references),
        runner_reconciliation_captured=bool(runner_state_paths or runner_journal_paths),
        runner_reconciliation_references=capture_runner_reconciliation_references(
            state_paths=runner_state_paths, journal_paths=runner_journal_paths))
    inventory = inventory.model_copy(update={
        "memory_activity_captured": _memory_activity_captured(presence),
        "memory_references": tuple(memory_references),
    })
    inventory = inventory.model_copy(update={
        "api_document_references": tuple(sorted(api_documents.values(), key=lambda item: item.asset_id)),
        "document_operation_references": tuple(sorted(operation_objects.values(), key=lambda item: (
            item.operation, item.source_kind, item.source_id, item.storage_uri))),
        "generation_object_references": tuple(sorted(generation_objects.values(), key=lambda item: (
            item.source_kind, item.source_id, item.storage_uri))),
        "local_file_references": tuple(sorted(local_files.values(), key=lambda item: item.artifact_id)),
        "runner_artifact_references": capture_runner_artifact_references(
            state_paths=runner_state_paths, journal_paths=runner_journal_paths, local_roots=runner_local_roots),
    })
    LOGGER.info("framework_model_call_inventory_observed",extra={
        "result_count":len(model_calls),"schema_relation":tables["model_call"],
        "schema_reason":"captured" if presence["model_call"] else "table_unavailable"})
    LOGGER.info("framework_approval_application_inventory_observed",extra={
        "result_count":len(approval_references),"schema_relation":tables["approval_decision"],
        "schema_reason":"captured" if inventory.approval_application_captured else "table_unavailable"})
    return _read_work_inventory(cur, inventory) if include_work_activity else inventory


def _capture_database_inventory_sync(settings, *, runner_state_paths: Sequence[str | Path] = (),
    runner_journal_paths: Sequence[str | Path] = (), runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False) -> FrameworkDatabaseBackupInventory:
    with postgres_connect(settings) as connection, connection.cursor() as cur:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            inventory = _read_database_backup_inventory(settings, cur, runner_state_paths=runner_state_paths,
                runner_journal_paths=runner_journal_paths, runner_local_roots=runner_local_roots, include_work_activity=include_work_activity)
            connection.commit()
            LOGGER.info("framework_database_backup_inventory_captured", extra={"object_count": (
                len(inventory.model_evidence_objects) + len(inventory.tool_artifact_references)
                + len(inventory.api_document_references) + len(inventory.document_operation_references)
                + len(inventory.generation_object_references) + len(inventory.runner_artifact_references))})
            return inventory
        except Exception as exc:
            connection.rollback()
            LOGGER.error("framework_database_backup_inventory_failed", extra={"error_type": type(exc).__name__})
            raise


async def capture_database_backup_inventory(settings, *, runner_state_paths: Sequence[str | Path] = (),
    runner_journal_paths: Sequence[str | Path] = (), runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False) -> FrameworkDatabaseBackupInventory:
    """Capture all configured reference tables in one read-only transaction.

    No upstream counterpart (checked: selected-checkpoint closure, PostgreSQL
    archive module, fixed saver schema, v4 §14.3): pg_dump exports bytes but not
    this application's cross-store reference identities. Reuse the original
    ledger/ToolArtifact readers and leave unresolved scopes visible.
    """
    return await asyncio.to_thread(_capture_database_inventory_sync, settings,
        runner_state_paths=runner_state_paths, runner_journal_paths=runner_journal_paths,
        runner_local_roots=runner_local_roots, include_work_activity=include_work_activity)


def _backup_postgres_views(settings, destination, *, dump_command, timeout, selection=None,
    runner_state_paths: Sequence[str | Path] = (), runner_journal_paths: Sequence[str | Path] = (),
    runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False):
    from src.runtime.framework_postgres_backup import backup_postgres_database

    inventory = None
    closure = None
    phase = "inventory"

    def read_snapshot(cur, snapshot_id):
        nonlocal inventory, closure, phase
        facts = _read_database_backup_inventory(settings, cur, runner_state_paths=runner_state_paths,
            runner_journal_paths=runner_journal_paths, runner_local_roots=runner_local_roots, include_work_activity=include_work_activity)
        inventory = FrameworkDatabaseBackupInventory.model_validate(facts.model_copy(update={
            "schema_version": 8 if include_work_activity else 6, "postgres_snapshot_id": snapshot_id}))
        if selection is not None:
            phase = "closure"
            facts = closure_reader._read_backup_closure(settings, cur, selection)
            closure = closure_reader.FrameworkBackupClosure.model_validate({**facts.model_dump(),
                "schema_version": 5, "postgres_snapshot_id": snapshot_id})
        phase = "dump"

    try:
        reference = backup_postgres_database(settings, destination, dump_command=dump_command,
            timeout=timeout, snapshot_reader=read_snapshot)
        LOGGER.info("framework_postgres_inventory_pair_captured", extra={"archive_sha256": reference.archive_sha256})
        return reference, inventory, closure
    except Exception as exc:
        LOGGER.error("framework_postgres_inventory_pair_failed", extra={"error_type": type(exc).__name__, "recovery_phase": phase})
        raise


def backup_postgres_database_with_inventory(settings, destination: Path, *, dump_command=("pg_dump",), timeout=120,
    runner_state_paths: Sequence[str | Path] = (), runner_journal_paths: Sequence[str | Path] = (),
    runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False):
    """Let the existing pg_dump exporter own both database read lifetimes."""
    reference, inventory, _ = _backup_postgres_views(settings, destination, dump_command=dump_command, timeout=timeout,
        runner_state_paths=runner_state_paths, runner_journal_paths=runner_journal_paths,
        runner_local_roots=runner_local_roots, include_work_activity=include_work_activity)
    return reference, inventory


def backup_postgres_recovery_point(settings, destination: Path, *, source, checkpoint_config,
    dump_command=("pg_dump",), timeout=120, runner_state_paths: Sequence[str | Path] = (),
    runner_journal_paths: Sequence[str | Path] = (), runner_local_roots: Sequence[str | Path] = (),
    include_work_activity: bool = False):
    """Read the selected closure and database inventory in the native dump exporter."""
    selection = closure_reader._prepare_backup_closure(settings, source, checkpoint_config)
    return _backup_postgres_views(settings, destination, dump_command=dump_command, timeout=timeout, selection=selection,
        runner_state_paths=runner_state_paths, runner_journal_paths=runner_journal_paths,
        runner_local_roots=runner_local_roots, include_work_activity=include_work_activity)


def write_database_backup_inventory(destination: Path, inventory: FrameworkDatabaseBackupInventory) -> str:
    inventory = FrameworkDatabaseBackupInventory.model_validate(inventory)
    return _publish_backup_model(destination, inventory, event_prefix="framework_database_backup_inventory")


async def backup_database_inventory_objects(storage, inventory: FrameworkDatabaseBackupInventory,
    destination: Path, *, bucket_name: str | None = None,
    bucket_names: Sequence[str] | None = None) -> ObjectBackupReference | None:
    """Consume every declared database object reference via the existing writer."""
    inventory = FrameworkDatabaseBackupInventory.model_validate(inventory)
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Object backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Object backup parent directory does not exist")
    allowed_buckets = closure_reader._normalize_bucket_names(bucket_name=bucket_name, bucket_names=bucket_names)
    prefixes = tuple(f'rustfs://{value}/' for value in allowed_buckets)
    declared = [item for _, item in backup_object_references(inventory)]
    if any(not item.storage_uri.startswith(prefixes) for item in declared):
        LOGGER.error("framework_database_inventory_object_reference_rejected", extra={"error_type": "BucketMismatch"})
        raise BackupClosureError("Database object is outside the configured backup bucket set")
    artifacts = await _resolve_tool_artifact_objects(storage, inventory.tool_artifact_references,
        bucket_names=allowed_buckets, local_file_references=inventory.local_file_references)
    references = [*declared, *artifacts]
    if not references:
        LOGGER.info("framework_database_inventory_no_external_objects")
        return None
    return await backup_framework_objects(storage, references, destination)
