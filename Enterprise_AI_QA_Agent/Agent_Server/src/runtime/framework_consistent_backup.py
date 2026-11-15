"""Read-only consistency closure for a framework backup point.

The closure is deliberately smaller than a restore writer.  It records the
identities that must be copied together so a deployment cannot mistake one
final checkpoint blob for a recoverable approval or Delta history.  Capture is
one PostgreSQL repeatable-read transaction; the follow-up export/restore step
will consume this contract without granting runtime owners database-admin
rights. Model assets cover all registered bindings of the selected Session;
the explicit checkpoint/Delta chain still belongs to the selected source.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any, Literal, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.framework_model_call import (
    FrameworkModelCallRecord, FrameworkModelEvidenceUpload, FrameworkModelObject,
)
from src.runtime.framework_object_backup import ObjectBackupItem, ObjectBackupReference, backup_framework_objects
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.schemas.runtime_binding import RuntimeCheckpointSource


LOGGER = logging.getLogger(__name__)


class BackupClosureError(ValueError):
    """The proposed backup does not contain the identities needed to restore."""


class FrameworkBackupObjectReference(BaseModel):
    """One durable model-ledger/upload origin for an external object identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    binding_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    origin: Literal["call_request", "response_observation", "wire_request", "wire_response", "upload_target"]
    source_id: str | None = Field(default=None, min_length=1)
    reference: FrameworkModelObject


class FrameworkBackupArtifactReference(BaseModel):
    """Durable ToolArtifact path identity; this does not prove object bytes were backed up."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str = Field(min_length=1)
    path: str = Field(min_length=1)
    storage_mode: str = Field(min_length=1)
    database_content_available: bool = False


class FrameworkBackupClosure(BaseModel):
    """Immutable identity inventory for one checkpoint recovery point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2, 3, 4, 5] = 4
    postgres_snapshot_id: str | None = Field(default=None, min_length=1, exclude_if=lambda value: value is None)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    checkpoint_schema: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    latest_checkpoint_id: str = Field(min_length=1)
    latest_checkpoint_namespace: str = ""
    latest_parent_checkpoint_id: str | None = None
    checkpoint_ids: tuple[str, ...] = Field(min_length=1)
    delta_checkpoint_ids: tuple[str, ...] = ()
    checkpoint_blob_keys: tuple[str, ...] = ()
    checkpoint_write_keys: tuple[str, ...] = ()
    application_identities: dict[str, tuple[str, ...]]
    model_evidence_objects: tuple[FrameworkBackupObjectReference, ...] = ()
    tool_artifact_references: tuple[FrameworkBackupArtifactReference, ...] = ()

    @field_validator("checkpoint_ids", "delta_checkpoint_ids", "checkpoint_blob_keys", "checkpoint_write_keys")
    @classmethod
    def unique_values(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Backup closure contains duplicate identities")
        return value

    @model_validator(mode="after")
    def validate_identity(self):
        if self.schema_version == 5 and self.postgres_snapshot_id is None:
            raise ValueError("Closure v5 requires its PostgreSQL exported snapshot identity")
        if self.schema_version < 5 and self.postgres_snapshot_id is not None:
            raise ValueError("Older closure versions have no exported snapshot provenance contract")
        if self.latest_checkpoint_id not in self.checkpoint_ids:
            raise ValueError("Latest checkpoint is absent from the backup closure")
        if self.session_id not in self.application_identities.get("session", ()):
            raise ValueError("Backup closure does not include its Session identity")
        if self.schema_version == 1 and self.model_evidence_objects:
            raise ValueError("Backup closure v1 has no model object inventory contract")
        if self.schema_version < 3 and self.tool_artifact_references:
            raise ValueError("Backup closure v1/v2 has no ToolArtifact path inventory contract")
        if self.schema_version < 4 and any(item.database_content_available
            for item in self.tool_artifact_references):
            raise ValueError("Backup closure v1/v2/v3 has no ToolArtifact database-content contract")
        artifact_ids = [item.artifact_id for item in self.tool_artifact_references]
        if len(artifact_ids) != len(set(artifact_ids)):
            raise ValueError("Backup closure contains a duplicate ToolArtifact reference")
        by_uri = {}
        origins = set()
        for item in self.model_evidence_objects:
            key = (item.binding_id, item.attempt_id, item.origin, item.source_id, item.reference.storage_uri)
            if key in origins:
                raise ValueError("Backup closure contains a duplicate model object origin")
            origins.add(key)
            previous = by_uri.setdefault(item.reference.storage_uri, item.reference)
            if previous.sha256 != item.reference.sha256 or previous.size_bytes != item.reference.size_bytes:
                raise ValueError("Backup closure contains conflicting model object identities")
        return self


def assert_backup_closure_complete(closure: FrameworkBackupClosure) -> None:
    """Reject a final-only checkpoint before any restore writer is invoked."""

    if closure.latest_parent_checkpoint_id is not None and closure.latest_parent_checkpoint_id not in closure.checkpoint_ids:
        raise BackupClosureError("checkpoint ancestor closure is incomplete")
    if set(closure.checkpoint_ids) != set(closure.delta_checkpoint_ids):
        raise BackupClosureError("Delta ancestor closure is incomplete")
    required = {"session", "task", "attempt"}
    missing = sorted(name for name in required if not closure.application_identities.get(name))
    if missing:
        raise BackupClosureError("application identity closure is incomplete: " + ",".join(missing))
    if closure.schema_version >= 3:
        artifact_ids = set(closure.application_identities.get("tool_artifact", ()))
        referenced_artifact_ids = {item.artifact_id for item in closure.tool_artifact_references}
        if artifact_ids != referenced_artifact_ids:
            raise BackupClosureError("ToolArtifact path reference closure is incomplete")


def backup_object_references(inventory) -> tuple[tuple[str, ObjectBackupItem], ...]:
    """One projection of declared digest/size facts for archive consumers.

    ToolArtifact paths have no declared digest; they still use the shared
    resolver. Preserve duplicate facts so the existing writer detects conflicts.
    """
    groups = [("model", tuple(item.reference for item in inventory.model_evidence_objects))]
    groups.extend((label, getattr(inventory, field, ())) for label, field in (
        ("API document", "api_document_references"),
        ("document operation", "document_operation_references"),
        ("generation", "generation_object_references")))
    runner_references = tuple(getattr(inventory, "runner_artifact_references", ()))
    incomplete_runner_objects = tuple(item for item in runner_references
        if item.storage_uri is not None and (item.sha256 is None or item.size_bytes is None))
    if incomplete_runner_objects:
        raise BackupClosureError("Runner artifact reference lacks a restorable digest or size")
    runner_items = tuple(item for item in runner_references if item.storage_uri is not None)
    groups.append(("Runner artifact", runner_items))
    return tuple((label, ObjectBackupItem(storage_uri=item.storage_uri, sha256=item.sha256, size_bytes=item.size_bytes))
        for label, items in groups for item in items)


def backup_external_object_uris(inventory) -> tuple[str, ...]:
    """Share the exact URI union between CLI preflight, manifest and trials."""
    uris = {item.storage_uri for _, item in backup_object_references(inventory)}
    uris.update(item.path for item in inventory.tool_artifact_references if item.path.startswith("rustfs://"))
    return tuple(sorted(uris))


def _table_name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", value):
        raise BackupClosureError("Backup table name is not a safe identifier")
    return value


def _table_exists(cur, name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) AS relation", ("public." + _table_name(name),))
    return cur.fetchone()["relation"] is not None


def _ids_for_session(cur, table: str, session_id: str) -> tuple[str, ...]:
    table = _table_name(table)
    cur.execute(sql.SQL("SELECT id FROM {} WHERE session_id=%s ORDER BY id").format(sql.Identifier(table)),
        (session_id,))
    return tuple(str(row["id"]) for row in cur.fetchall())


def _model_evidence_objects(cur, settings, binding_id: str) -> tuple[FrameworkBackupObjectReference, ...]:
    base = _table_name(settings.database.postgres_agent_task_table)
    references = []

    def append(attempt_id, origin, source_id, reference):
        if reference is not None:
            references.append(FrameworkBackupObjectReference(binding_id=binding_id,
                attempt_id=attempt_id, origin=origin, source_id=source_id, reference=reference))

    calls = _table_name(base + "_model_call")
    if _table_exists(cur, calls):
        cur.execute(sql.SQL("SELECT attempt_id,record FROM {} WHERE binding_id=%s ORDER BY attempt_id")
            .format(sql.Identifier(calls)), (binding_id,))
        for row in cur.fetchall():
            call = FrameworkModelCallRecord.model_validate(row["record"])
            if call.binding_id != binding_id or call.intent.attempt_id != str(row["attempt_id"]):
                raise BackupClosureError("Model call object reference has a changed ledger identity")
            append(call.intent.attempt_id, "call_request", None, call.request)
            for item in call.response_observations:
                append(call.intent.attempt_id, "response_observation", item.observation_id, item.response)
            for item in call.wire_observations:
                append(call.intent.attempt_id, "wire_request", item.observation_id, item.request)
                append(call.intent.attempt_id, "wire_response", item.observation_id, item.response)

    uploads = _table_name(base + "_model_upload")
    if _table_exists(cur, uploads):
        cur.execute(sql.SQL("SELECT attempt_id,upload_id,record FROM {} WHERE binding_id=%s ORDER BY attempt_id,upload_id")
            .format(sql.Identifier(uploads)), (binding_id,))
        for row in cur.fetchall():
            upload = FrameworkModelEvidenceUpload.model_validate(row["record"])
            if (upload.binding_id != binding_id or upload.intent.attempt_id != str(row["attempt_id"])
                or upload.upload_id != str(row["upload_id"])):
                raise BackupClosureError("Model upload object reference has a changed journal identity")
            append(upload.intent.attempt_id, "upload_target", upload.upload_id, upload.target)

    return tuple(sorted(references, key=lambda item: (item.attempt_id, item.origin, item.source_id or "",
        item.reference.storage_uri)))


def _tool_artifact_references(cur, settings, session_id: str) -> tuple[FrameworkBackupArtifactReference, ...]:
    table = _table_name(settings.database.postgres_tool_artifact_table)
    if not _table_exists(cur, table):
        return ()
    cur.execute(sql.SQL("SELECT id,path,storage_mode,(content_text <> '') AS database_content_available "
        "FROM {} WHERE session_id=%s ORDER BY id")
        .format(sql.Identifier(table)), (session_id,))
    return tuple(FrameworkBackupArtifactReference(
        artifact_id=str(row["id"]), path=str(row["path"]), storage_mode=str(row["storage_mode"]),
        database_content_available=bool(row["database_content_available"]),
    ) for row in cur.fetchall())


def _prepare_backup_closure(settings, source: RuntimeCheckpointSource, checkpoint_config: Mapping[str, Any]):
    source = RuntimeCheckpointSource.model_validate(source)
    configurable = dict((checkpoint_config or {}).get("configurable", {}))
    if configurable.get("thread_id") != source.binding.thread_id:
        raise BackupClosureError("Checkpoint thread does not match the runtime binding")
    logical_namespace = str(configurable.get("checkpoint_ns", ""))
    physical_namespace = source.binding.checkpoint_namespace + (
        "|" + logical_namespace if logical_namespace else ""
    )
    latest_id = str(configurable.get("checkpoint_id") or "")
    if not latest_id:
        raise BackupClosureError("A concrete checkpoint is required for a backup point")

    schema = _table_name(settings.deep_agents.checkpoint_schema)
    return source, schema, physical_namespace, latest_id


def _read_backup_closure(settings, cur, selection) -> FrameworkBackupClosure:
    source, schema, physical_namespace, latest_id = selection
    session_table = _table_name(settings.database.postgres_session_table)
    cur.execute(sql.SQL("SELECT id FROM {} WHERE id=%s").format(sql.Identifier(session_table)),
        (source.binding.session_id,))
    if cur.fetchone() is None:
        raise BackupClosureError("Backup Session identity is missing")

    checkpoints = sql.Identifier(schema, "checkpoints")
    cur.execute(sql.SQL("SELECT checkpoint_id,parent_checkpoint_id,checkpoint FROM {} "
        "WHERE thread_id=%s AND checkpoint_ns=%s").format(checkpoints),
        (source.binding.thread_id, physical_namespace))
    rows = {str(row["checkpoint_id"]): row for row in cur.fetchall()}
    chain: list[str] = []
    current = latest_id
    while current:
        row = rows.get(current)
        if row is None:
            raise BackupClosureError("checkpoint ancestor closure is incomplete")
        if current in chain:
            raise BackupClosureError("checkpoint ancestor chain contains a cycle")
        chain.append(current)
        current = str(row["parent_checkpoint_id"]) if row["parent_checkpoint_id"] else ""
    chain = list(reversed(chain))
    parent = rows[latest_id]["parent_checkpoint_id"]

    ids = list(chain)
    writes = sql.Identifier(schema, "checkpoint_writes")
    cur.execute(sql.SQL("SELECT checkpoint_id,task_id,idx,channel,task_path FROM {} "
        "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=ANY(%s) "
        "ORDER BY checkpoint_id,task_path,task_id,idx").format(writes),
        (source.binding.thread_id, physical_namespace, ids))
    write_keys = tuple(
        f"{row['checkpoint_id']}:{row['task_path']}:{row['task_id']}:{row['idx']}:{row['channel']}"
        for row in cur.fetchall()
    )

    blob_versions: set[tuple[str, str]] = set()
    for checkpoint_id in chain:
        values = rows[checkpoint_id]["checkpoint"] or {}
        for channel, version in (values.get("channel_versions") or {}).items():
            blob_versions.add((str(channel), str(version)))
    blobs = sql.Identifier(schema, "checkpoint_blobs")
    cur.execute(sql.SQL("SELECT channel,version FROM {} WHERE thread_id=%s AND checkpoint_ns=%s")
        .format(blobs), (source.binding.thread_id, physical_namespace))
    blob_keys = tuple(sorted(
        f"{channel}:{version}" for channel, version in (
            (str(row["channel"]), str(row["version"])) for row in cur.fetchall()
        ) if (channel, version) in blob_versions
    ))
    # PostgresSaver.put (3.1.2) keeps primitives inline, and official
    # DeltaChannel omits non-snapshot values in favor of ancestor
    # writes. A channel version therefore does not promise a blob.
    # Inventory the actual rows; byte-complete backup/restore is
    # verified through pg_dump and the official graph consumer.

    database = settings.database
    identities: dict[str, tuple[str, ...]] = {
        "session": (source.binding.session_id,),
        "message": _ids_for_session(cur, database.postgres_message_table, source.binding.session_id),
        "event": _ids_for_session(cur, database.postgres_event_table, source.binding.session_id),
        "snapshot": _ids_for_session(cur, database.postgres_snapshot_table, source.binding.session_id),
        "approval": _ids_for_session(cur, database.postgres_approval_table, source.binding.session_id),
    }
    task_table = _table_name(database.postgres_agent_task_table)
    cur.execute(sql.SQL("SELECT id FROM {} WHERE session_id=%s ORDER BY id").format(sql.Identifier(task_table)),
        (source.binding.session_id,))
    identities["task"] = tuple(str(row["id"]) for row in cur.fetchall())
    attempt_table = _table_name(database.postgres_agent_attempt_table)
    cur.execute(sql.SQL("SELECT attempt.id FROM {} attempt JOIN {} task ON task.id=attempt.task_id "
        "WHERE task.session_id=%s ORDER BY attempt.id").format(
            sql.Identifier(attempt_table), sql.Identifier(task_table)), (source.binding.session_id,))
    identities["attempt"] = tuple(str(row["id"]) for row in cur.fetchall())
    optional = {
        "tool_job": database.postgres_tool_job_table,
        "tool_artifact": database.postgres_tool_artifact_table,
    }
    for label, table in optional.items():
        identities[label] = _ids_for_session(cur, table, source.binding.session_id) if _table_exists(cur, table) else ()

    # Session rows include all Turns; retain the model assets of
    # those bindings in the same read-only snapshot as well.
    owners = _table_name(runtime_owner_table(settings))
    cur.execute(sql.SQL("SELECT binding_id FROM {} WHERE session_id=%s ORDER BY binding_id")
        .format(sql.Identifier(owners)), (source.binding.session_id,))
    identities["runtime_binding"] = tuple(str(row["binding_id"]) for row in cur.fetchall())
    model_objects = tuple(item for binding_id in identities["runtime_binding"]
        for item in _model_evidence_objects(cur, settings, binding_id))
    tool_artifact_references = _tool_artifact_references(cur, settings, source.binding.session_id)

    links = f"{task_table}_interrupt"
    if _table_exists(cur, links):
        cur.execute(sql.SQL("SELECT link.approval_id FROM {} link JOIN {} approval "
            "ON approval.id=link.approval_id WHERE approval.session_id=%s ORDER BY link.approval_id").format(
                sql.Identifier(links), sql.Identifier(database.postgres_approval_table)),
            (source.binding.session_id,))
        identities["approval_link"] = tuple(str(row["approval_id"]) for row in cur.fetchall())
    else:
        identities["approval_link"] = ()
    decisions = f"{task_table}_decision"
    if _table_exists(cur, decisions):
        cur.execute(sql.SQL("SELECT decision.decision_id FROM {} decision JOIN {} link "
            "ON link.approval_id=decision.approval_id JOIN {} approval ON approval.id=link.approval_id "
            "WHERE approval.session_id=%s ORDER BY decision.decision_id").format(
                sql.Identifier(decisions), sql.Identifier(links), sql.Identifier(database.postgres_approval_table)),
            (source.binding.session_id,))
        identities["decision"] = tuple(str(row["decision_id"]) for row in cur.fetchall())
    else:
        identities["decision"] = ()
    closure = FrameworkBackupClosure(
        binding_fingerprint=source.binding.fingerprint,
        session_id=source.binding.session_id,
        thread_id=source.binding.thread_id,
        checkpoint_schema=schema,
        latest_checkpoint_id=latest_id,
        latest_checkpoint_namespace=physical_namespace,
        latest_parent_checkpoint_id=str(parent) if parent else None,
        checkpoint_ids=tuple(chain),
        delta_checkpoint_ids=tuple(chain),
        checkpoint_blob_keys=blob_keys,
        checkpoint_write_keys=write_keys,
        application_identities=identities,
        model_evidence_objects=model_objects,
        tool_artifact_references=tool_artifact_references,
    )
    assert_backup_closure_complete(closure)
    LOGGER.info("framework_backup_closure_captured", extra={
        "session_id": closure.session_id,
        "thread_id": closure.thread_id,
        "latest_checkpoint_id": closure.latest_checkpoint_id,
        "checkpoint_count": len(closure.checkpoint_ids),
        "delta_write_count": len(closure.checkpoint_write_keys),
        "application_identity_counts": {
            name: len(values) for name, values in closure.application_identities.items()
        },
        "model_evidence_object_reference_count": len(closure.model_evidence_objects),
        "model_evidence_object_count": len({item.reference.storage_uri for item in closure.model_evidence_objects}),
        "tool_artifact_reference_count": len(closure.tool_artifact_references),
    })
    return closure


def _capture_sync(settings, source: RuntimeCheckpointSource, checkpoint_config: Mapping[str, Any]) -> FrameworkBackupClosure:
    selection = _prepare_backup_closure(settings, source, checkpoint_config)
    with postgres_connect(settings) as connection, connection.cursor() as cur:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            closure = _read_backup_closure(settings, cur, selection)
            connection.commit()
            return closure
        except Exception:
            connection.rollback()
            raise


async def capture_backup_closure(settings, *, source: RuntimeCheckpointSource, checkpoint_config: Mapping[str, Any]) -> FrameworkBackupClosure:
    """Capture one read-only application/checkpoint/Delta identity closure."""

    return await asyncio.to_thread(_capture_sync, settings, source, checkpoint_config)


def write_backup_closure(destination: Path, closure: FrameworkBackupClosure) -> str:
    """Atomically publish one validated closure JSON file without replacing prior evidence."""

    closure = FrameworkBackupClosure.model_validate(closure)
    assert_backup_closure_complete(closure)
    return _publish_backup_model(destination, closure, event_prefix="framework_backup_closure")


def _publish_backup_model(destination: Path, model: BaseModel, *, event_prefix: str) -> str:
    """Publish private maintenance metadata using the same exclusive JSON writer."""

    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Backup closure destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Backup closure destination directory does not exist")

    payload = model.model_dump_json(indent=2).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".framework-closure-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, destination)
        digest = hashlib.sha256(payload).hexdigest()
        LOGGER.info(event_prefix + "_published")
        return digest
    except Exception as exc:
        LOGGER.error(event_prefix + "_publish_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


async def backup_tool_artifact_objects(
    storage,
    closure: FrameworkBackupClosure,
    destination: Path,
    *,
    bucket_name: str | None = None,
    bucket_names: Sequence[str] | None = None,
) -> ObjectBackupReference | None:
    """Archive RustFS bytes referenced by a captured closure after its DB transaction ends."""

    closure = FrameworkBackupClosure.model_validate(closure)
    assert_backup_closure_complete(closure)
    allowed_buckets = _normalize_bucket_names(bucket_name=bucket_name, bucket_names=bucket_names)
    if closure.schema_version < 3 and closure.application_identities.get("tool_artifact"):
        raise BackupClosureError("Backup closure version does not include ToolArtifact paths")
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Object backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Object backup parent directory does not exist")

    references = await _resolve_tool_artifact_objects(storage, closure.tool_artifact_references,
        bucket_names=allowed_buckets)
    if not references:
        LOGGER.info("framework_tool_artifact_backup_no_external_objects")
        return None
    return await backup_framework_objects(storage, references, destination)


def _normalize_bucket_names(*, bucket_name: str | None = None,
    bucket_names: Sequence[str] | None = None) -> tuple[str, ...]:
    if bucket_name is not None and bucket_names is not None:
        raise BackupClosureError("Choose bucket_name or bucket_names, not both")
    values = tuple(bucket_names) if bucket_names is not None else ((bucket_name,) if bucket_name else ())
    if not values or any(not isinstance(value, str) or not value or "/" in value for value in values):
        raise BackupClosureError("At least one configured RustFS bucket is required")
    if len(values) != len(set(values)):
        raise BackupClosureError("Configured RustFS buckets must be unique")
    return values


async def _resolve_tool_artifact_objects(storage, artifacts, *,
    bucket_name: str | None = None, bucket_names: Sequence[str] | None = None,
    local_file_references=()) -> tuple[ObjectBackupItem, ...]:
    """Resolve durable paths once, shared by checkpoint and database inventories."""

    allowed_buckets = _normalize_bucket_names(bucket_name=bucket_name, bucket_names=bucket_names)
    references: dict[str, ObjectBackupItem] = {}
    local_files = {}
    for item in local_file_references:
        if item.status == "present" and item.sha256 is not None and item.size_bytes is not None:
            if item.artifact_id in local_files:
                raise BackupClosureError("Local artifact backup contains a duplicate identity")
            local_files[item.artifact_id] = item
    for artifact in artifacts:
        if artifact.path.startswith("rustfs://"):
            bucket = artifact.path[len("rustfs://"):].split("/", 1)[0]
            if bucket not in allowed_buckets:
                LOGGER.error("framework_tool_artifact_backup_reference_failed", extra={
                    "artifact_id": artifact.artifact_id, "error_type": "BucketMismatch",
                })
                raise BackupClosureError(
                    f"ToolArtifact {artifact.artifact_id} is outside the configured backup bucket set"
                )
            if artifact.path in references:
                continue
            try:
                observed = await storage.read_object_uri(artifact.path)
                content = observed["content"]
                if not isinstance(content, (bytes, bytearray, memoryview)):
                    raise TypeError("RustFS returned non-binary ToolArtifact content")
                content = bytes(content)
                references[artifact.path] = ObjectBackupItem(
                    storage_uri=artifact.path,
                    sha256=hashlib.sha256(content).hexdigest(),
                    size_bytes=len(content),
                )
            except Exception as exc:
                LOGGER.error("framework_tool_artifact_backup_reference_failed", extra={
                    "artifact_id": artifact.artifact_id, "error_type": type(exc).__name__,
                })
                raise RuntimeError(
                    f"Failed to resolve RustFS bytes for ToolArtifact {artifact.artifact_id} "
                    f"(error_type={type(exc).__name__})"
                ) from exc
            continue

        if (artifact.path.startswith("inline://") and artifact.storage_mode == "inline_text"
            and artifact.database_content_available):
            continue

        if artifact.artifact_id in local_files:
            if local_files[artifact.artifact_id].path != artifact.path or "://" in artifact.path:
                raise BackupClosureError("Local artifact path differs from its inventory observation")
            # The object writer selects RustFS bytes; the same inventory's
            # local writer/manifest must carry these separately, with a digest.
            LOGGER.info("framework_tool_artifact_backup_local_file_selected", extra={
                "artifact_id": artifact.artifact_id, "filesystem_boundary": "local_file_archive",
            })
            continue

        LOGGER.error("framework_tool_artifact_backup_reference_failed", extra={
            "artifact_id": artifact.artifact_id, "error_type": "UnrestorablePath",
        })
        raise BackupClosureError(
            f"ToolArtifact {artifact.artifact_id} does not have a restorable object reference"
        )

    return tuple(references[uri] for uri in sorted(references))
