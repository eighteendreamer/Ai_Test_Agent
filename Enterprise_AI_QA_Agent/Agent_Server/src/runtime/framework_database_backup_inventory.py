"""Read all configured application reference tables in one PostgreSQL snapshot.

This is a maintenance inventory, not proof of producer quiescence, object bytes,
or a restore point shared with other stores. Unlike a selected-checkpoint closure,
it keeps forks, child namespaces, queued bindings and unbound checkpoint records.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import logging
import os
from pathlib import Path
import stat
from typing import Literal
from collections.abc import Mapping

from pydantic import BaseModel, ConfigDict, Field, model_validator
from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime import framework_consistent_backup as closure_reader
from src.runtime.framework_consistent_backup import (
    BackupClosureError, FrameworkBackupArtifactReference, FrameworkBackupObjectReference,
    _model_evidence_objects, _publish_backup_model, _resolve_tool_artifact_objects, _table_name, _tool_artifact_references,
)
from src.runtime.framework_object_backup import ObjectBackupReference, backup_framework_objects
from src.runtime.framework_object_backup import ObjectBackupItem
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.api_docs import ApiDocRecord, ApiDocSubmission, ApiDocVersionRecord, ApiDocumentAsset
from src.schemas.generation_receipts import GenerationObject


LOGGER = logging.getLogger(__name__)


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


def _observe_local_tool_artifact(artifact, artifact_root: Path) -> FrameworkLocalFileReference:
    """Read local facts, separately from PostgreSQL MVCC and object archives."""
    identity = {"artifact_id": artifact.artifact_id, "path": artifact.path}
    if "://" in artifact.path:
        return FrameworkLocalFileReference(**identity, status="unsupported_uri")
    try:
        # Match ArtifactStorageService._store_artifact_dict: relative artifact
        # paths are relative to the process cwd; the configured root is not cwd.
        path = Path(artifact.path).resolve()
        if artifact_root not in path.parents:
            return FrameworkLocalFileReference(**identity, status="outside_root")
        before = path.stat()
        if not stat.S_ISREG(before.st_mode):
            return FrameworkLocalFileReference(**identity, status="not_file")
        with path.open("rb") as stream:
            opened = os.fstat(stream.fileno())
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
            after_read = os.fstat(stream.fileno())
        after = path.stat()
        def fingerprint(value):
            return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
        if len({fingerprint(item) for item in (before, opened, after_read, after)}) != 1:
            return FrameworkLocalFileReference(**identity, status="changed_during_read")
        return FrameworkLocalFileReference(**identity, status="present", sha256=digest, size_bytes=after.st_size)
    except FileNotFoundError:
        return FrameworkLocalFileReference(**identity, status="missing")
    except (OSError, ValueError) as exc:
        LOGGER.warning("framework_local_artifact_observation_failed", extra={
            "artifact_id": artifact.artifact_id, "error_type": type(exc).__name__})
        return FrameworkLocalFileReference(**identity, status="unreadable")


class FrameworkGenerationObjectReference(BaseModel):
    """Durable case-generation object identity without generation response bodies."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["group_scope", "task_response", "task_receipt", "retry_response"]
    source_id: str = Field(min_length=1)
    storage_uri: str = Field(pattern=r"^rustfs://[^/]+/.+")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=1, strict=True)


class FrameworkDatabaseBackupInventory(BaseModel):
    """Private reference facts for one configured table family, not all tenants."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    schema_version: Literal[1, 2] = 1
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

    @model_validator(mode="after")
    def validate_snapshot_provenance(self):
        if self.schema_version == 2 and self.postgres_snapshot_id is None:
            raise ValueError("Inventory v2 requires its PostgreSQL exported snapshot identity")
        if self.schema_version == 1 and self.postgres_snapshot_id is not None:
            raise ValueError("Inventory v1 has no exported snapshot provenance contract")
        return self


def _read_database_backup_inventory(settings, cur) -> FrameworkDatabaseBackupInventory:
    db = settings.database
    schema = _table_name(settings.deep_agents.checkpoint_schema)
    tables = {
        "session": _table_name(db.postgres_session_table),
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
    cur.execute("SELECT current_database() AS database,current_timestamp AS observed_at, "
        "pg_current_snapshot()::text AS snapshot")
    point = dict(cur.fetchone())
    presence = {}
    for label, table in tables.items():
        cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (table,))
        presence[label] = cur.fetchone()["present"]
    sessions, bindings = (), []
    if presence["session"]:
        cur.execute(sql.SQL("SELECT id FROM {} ORDER BY id").format(sql.Identifier(tables["session"])))
        sessions = tuple(str(row["id"]) for row in cur.fetchall())
    if presence["runtime_binding"]:
        # Never select owner tokens, epochs, leases or worker authority.
        cur.execute(sql.SQL("SELECT binding_id,session_id,thread_id,runtime_binding FROM {} ORDER BY binding_id")
            .format(sql.Identifier(tables["runtime_binding"])))
        for row in cur.fetchall():
            binding = RuntimeBinding.model_validate(row["runtime_binding"])
            if (binding.binding_id, binding.session_id, binding.thread_id) != (
                row["binding_id"], row["session_id"], row["thread_id"]):
                raise BackupClosureError("Database inventory runtime binding identity differs from its row")
            bindings.append(binding)
    # Keep ledger references even if their registration is absent. The
    # inventory records facts, never silently drops unresolved sources.
    model_binding_ids = {binding.binding_id for binding in bindings}
    for label in ("model_call", "model_upload"):
        if presence[label]:
            cur.execute(sql.SQL("SELECT DISTINCT binding_id FROM {} ORDER BY binding_id")
                .format(sql.Identifier(tables[label])))
            model_binding_ids.update(str(row["binding_id"]) for row in cur.fetchall())
    model_objects = tuple(item for binding_id in sorted(model_binding_ids)
        for item in _model_evidence_objects(cur, settings, binding_id))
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
    by_thread = {binding.thread_id: binding for binding in bindings}
    inventory_scopes = []
    for (thread, namespace), values in sorted(scopes.items()):
        binding = by_thread.get(thread)
        associated = binding is not None and (namespace == binding.checkpoint_namespace
            or namespace.startswith(binding.checkpoint_namespace + "|"))
        inventory_scopes.append(FrameworkCheckpointInventory(thread_id=thread,
            checkpoint_namespace=namespace, binding_id=binding.binding_id if associated else None, **values))
    inventory = FrameworkDatabaseBackupInventory(source_database=point["database"], checkpoint_schema=schema,
        observed_at=point["observed_at"], database_snapshot=point["snapshot"], source_tables=tables,
        table_presence=presence, session_ids=sessions, runtime_bindings=tuple(bindings),
        artifact_sessions=artifact_sessions, checkpoint_scopes=tuple(inventory_scopes),
        model_evidence_objects=model_objects, tool_artifact_references=tuple(artifacts))
    inventory = inventory.model_copy(update={
        "api_document_references": tuple(sorted(api_documents.values(), key=lambda item: item.asset_id)),
        "document_operation_references": tuple(sorted(operation_objects.values(), key=lambda item: (
            item.operation, item.source_kind, item.source_id, item.storage_uri))),
        "generation_object_references": tuple(sorted(generation_objects.values(), key=lambda item: (
            item.source_kind, item.source_id, item.storage_uri))),
        "local_file_references": tuple(sorted(local_files.values(), key=lambda item: item.artifact_id)),
    })
    return inventory


def _capture_database_inventory_sync(settings) -> FrameworkDatabaseBackupInventory:
    with postgres_connect(settings) as connection, connection.cursor() as cur:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        try:
            inventory = _read_database_backup_inventory(settings, cur)
            connection.commit()
            LOGGER.info("framework_database_backup_inventory_captured", extra={"object_count": (
                len(inventory.model_evidence_objects) + len(inventory.tool_artifact_references)
                + len(inventory.api_document_references) + len(inventory.document_operation_references)
                + len(inventory.generation_object_references))})
            return inventory
        except Exception as exc:
            connection.rollback()
            LOGGER.error("framework_database_backup_inventory_failed", extra={"error_type": type(exc).__name__})
            raise


async def capture_database_backup_inventory(settings) -> FrameworkDatabaseBackupInventory:
    """Capture all configured reference tables in one read-only transaction.

    No upstream counterpart (checked: selected-checkpoint closure, PostgreSQL
    archive module, fixed saver schema, v4 §14.3): pg_dump exports bytes but not
    this application's cross-store reference identities. Reuse the original
    ledger/ToolArtifact readers and leave unresolved scopes visible.
    """
    return await asyncio.to_thread(_capture_database_inventory_sync, settings)


def _backup_postgres_views(settings, destination, *, dump_command, timeout, selection=None):
    from src.runtime.framework_postgres_backup import backup_postgres_database

    inventory = None
    closure = None
    phase = "inventory"

    def read_snapshot(cur, snapshot_id):
        nonlocal inventory, closure, phase
        facts = _read_database_backup_inventory(settings, cur)
        inventory = FrameworkDatabaseBackupInventory.model_validate(facts.model_copy(update={
            "schema_version": 2, "postgres_snapshot_id": snapshot_id}))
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


def backup_postgres_database_with_inventory(settings, destination: Path, *, dump_command=("pg_dump",), timeout=120):
    """Let the existing pg_dump exporter own both database read lifetimes."""
    reference, inventory, _ = _backup_postgres_views(settings, destination, dump_command=dump_command, timeout=timeout)
    return reference, inventory


def backup_postgres_recovery_point(settings, destination: Path, *, source, checkpoint_config,
    dump_command=("pg_dump",), timeout=120):
    """Read the selected closure and database inventory in the native dump exporter."""
    selection = closure_reader._prepare_backup_closure(settings, source, checkpoint_config)
    return _backup_postgres_views(settings, destination, dump_command=dump_command, timeout=timeout, selection=selection)


def write_database_backup_inventory(destination: Path, inventory: FrameworkDatabaseBackupInventory) -> str:
    inventory = FrameworkDatabaseBackupInventory.model_validate(inventory)
    return _publish_backup_model(destination, inventory, event_prefix="framework_database_backup_inventory")


async def backup_database_inventory_objects(storage, inventory: FrameworkDatabaseBackupInventory,
    destination: Path, *, bucket_name: str) -> ObjectBackupReference | None:
    """Consume every declared database object reference via the existing writer."""
    inventory = FrameworkDatabaseBackupInventory.model_validate(inventory)
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Object backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Object backup parent directory does not exist")
    if not bucket_name or '/' in bucket_name:
        raise BackupClosureError("A single configured RustFS bucket is required for database inventory backup")
    prefix = f'rustfs://{bucket_name}/'
    models = [item.reference for item in inventory.model_evidence_objects]
    api_documents = [ObjectBackupItem(storage_uri=item.storage_uri, sha256=item.sha256, size_bytes=item.size_bytes)
        for item in inventory.api_document_references]
    operation_objects = [ObjectBackupItem(storage_uri=item.storage_uri, sha256=item.sha256, size_bytes=item.size_bytes)
        for item in inventory.document_operation_references]
    generation_objects = [ObjectBackupItem(storage_uri=item.storage_uri, sha256=item.sha256, size_bytes=item.size_bytes)
        for item in inventory.generation_object_references]
    if any(not item.storage_uri.startswith(prefix) for item in [*models, *api_documents, *operation_objects, *generation_objects]):
        LOGGER.error("framework_database_inventory_object_reference_rejected", extra={"error_type": "BucketMismatch"})
        raise BackupClosureError("Database model object is outside the configured backup bucket")
    artifacts = await _resolve_tool_artifact_objects(storage, inventory.tool_artifact_references, bucket_name=bucket_name)
    references = [*models, *api_documents, *operation_objects, *generation_objects, *artifacts]
    if not references:
        LOGGER.info("framework_database_inventory_no_external_objects")
        return None
    return await backup_framework_objects(storage, references, destination)
