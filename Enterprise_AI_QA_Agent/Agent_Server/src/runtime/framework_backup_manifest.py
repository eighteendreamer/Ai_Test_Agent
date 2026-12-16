"""Bind independent operator archives to one verified recovery point.

The existing PostgreSQL, MySQL, Redis, checkpoint and object archives each
have their own integrity reference. There is no upstream cross-store manifest
for this application (checked: the repository's four archive modules and v4
§14.3), so this maintenance-only contract binds those references without
granting runtime workers new permissions or pretending to provide a distributed
transaction.
"""
from __future__ import annotations

import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.runtime.framework_consistent_backup import (
    FrameworkBackupClosure, assert_backup_closure_complete, backup_object_references, backup_external_object_uris,
)
from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory
from src.runtime.framework_mysql_backup import MySQLBackupReference
from src.runtime.framework_object_backup import ObjectBackupReference, validate_framework_object_archive
from src.runtime.framework_runner_backup import (
    RunnerBackupReference, match_runner_archive_artifact_references, validate_runner_archive,
)
from src.runtime.framework_local_file_backup import (
    LocalFileBackupReference, match_local_file_archive_references, validate_local_file_archive,
)
from src.runtime.framework_postgres_backup import PostgresBackupReference
from src.runtime.framework_redis_backup import RedisBackupReference


LOGGER = logging.getLogger(__name__)


class BackupManifestError(ValueError):
    """The independent archive references cannot form one recovery point."""


class FrameworkBackupQuiescenceEvidence(BaseModel):
    """Operator/deployment observation bound to a v3 backup manifest.

    No upstream cross-store quiescence record exists (checked: the native
    PostgreSQL, MySQL, Redis and object archive APIs).  This sidecar carries a
    hash-bound observation; it does not stop producers or claim that
    an application owner can administer those services.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    evidence_id: str = Field(min_length=1)
    observed_at: datetime
    components: tuple[Literal[
        "postgres", "mysql", "redis", "object_storage", "runner", "local_files",
    ], ...] = Field(min_length=1)
    producer_writes: Literal["stopped"] = "stopped"
    consumer_claims: Literal["drained"] = "drained"
    method: Literal["operator_attestation", "deployment_probe"]

    @field_validator("components")
    @classmethod
    def unique_components(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Quiescence evidence contains duplicate components")
        return value


class FrameworkBackupManifestAudit(BaseModel):
    """Read-only manifest integrity and deployment-quiescence status."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    manifest_id: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    verified: Literal[True] = True
    quiescence_status: Literal["unverified", "attested"]
    issues: tuple[Literal["producer_quiescence_unverified"], ...] = ()


class FrameworkBackupManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2, 3] = 1
    manifest_id: str = Field(min_length=1)
    captured_at: datetime
    postgres: PostgresBackupReference
    mysql: MySQLBackupReference
    redis: RedisBackupReference
    closure: FrameworkBackupClosure
    closure_file: str = Field(min_length=1)
    closure_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    postgres_file: str = "postgres.dump"
    mysql_file: str = "mysql.sql"
    redis_file: str = "redis.zip"
    object_archive: ObjectBackupReference | None = None
    object_archive_file: str | None = None
    runner_archive: RunnerBackupReference | None = None
    runner_archive_file: str | None = None
    local_file_archive: LocalFileBackupReference | None = None
    local_file_archive_file: str | None = None
    # Explicit maintenance opt-in. Missing fields remain absent on v1 wire.
    database_inventory: FrameworkDatabaseBackupInventory | None = Field(default=None, exclude_if=lambda value: value is None)
    database_inventory_file: str | None = Field(default=None, exclude_if=lambda value: value is None)
    database_inventory_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None)
    quiescence_evidence_file: str | None = Field(default=None, exclude_if=lambda value: value is None)
    quiescence_evidence_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$", exclude_if=lambda value: value is None)

    @field_validator("closure_file", "object_archive_file", "runner_archive_file", "local_file_archive_file",
        "database_inventory_file", "quiescence_evidence_file")
    @classmethod
    def relative_file(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value)
            or value.startswith("/") or any(part == ".." for part in value.split("/"))):
            raise BackupManifestError("Manifest file names must be relative")
        return value

    @property
    def object_reference_inventory(self) -> FrameworkBackupClosure | FrameworkDatabaseBackupInventory:
        return self.database_inventory if self.database_inventory is not None else self.closure

    @property
    def external_object_uris(self) -> tuple[str, ...]:
        return backup_external_object_uris(self.object_reference_inventory)

    @property
    def external_object_count(self) -> int:
        return len(self.external_object_uris)

    @model_validator(mode="after")
    def validate_recovery_point(self):
        # Match the capture/publish gate for caller-supplied closure JSON too.
        assert_backup_closure_complete(self.closure)
        if self.closure.schema_version == 5 and self.closure.postgres_snapshot_id != self.postgres.snapshot_id:
            raise BackupManifestError("Closure exported snapshot differs from PostgreSQL archive")
        self._validate_database_inventory()
        expected_closure_sha256 = hashlib.sha256(
            self.closure.model_dump_json(indent=2).encode("utf-8")
        ).hexdigest()
        if self.closure_sha256 != expected_closure_sha256:
            raise BackupManifestError("Manifest closure SHA-256 does not match the serialized closure")
        if self.external_object_count:
            if self.object_archive is None or not self.object_archive_file:
                raise BackupManifestError("Manifest requires an object archive for external object references")
            if self.object_archive.object_count != self.external_object_count:
                raise BackupManifestError("Manifest object count differs from closure object references")
        elif self.object_archive is not None or self.object_archive_file is not None:
            raise BackupManifestError("Manifest has an object archive without external object references")
        if (self.runner_archive is None) != (self.runner_archive_file is None):
            raise BackupManifestError("Manifest requires both Runner archive and archive file")
        if (self.local_file_archive is None) != (self.local_file_archive_file is None):
            raise BackupManifestError("Manifest requires both local file archive and archive file")
        evidence_fields = (self.quiescence_evidence_file, self.quiescence_evidence_sha256)
        if self.schema_version == 3:
            if any(value is None for value in evidence_fields):
                raise BackupManifestError("Manifest v3 requires quiescence evidence file and SHA-256")
        elif any(value is not None for value in evidence_fields):
            raise BackupManifestError("Quiescence evidence requires manifest schema version 3")
        return self

    def _validate_database_inventory(self) -> None:
        fields = (self.database_inventory, self.database_inventory_file, self.database_inventory_sha256)
        if self.schema_version == 1:
            if any(value is not None for value in fields):
                raise BackupManifestError("Manifest v1 cannot include database inventory")
            return
        if self.schema_version == 3 and all(value is None for value in fields):
            return
        if any(value is None for value in fields):
            message = ("Manifest v2 requires database inventory, file and SHA-256"
                if self.schema_version == 2 else "Manifest requires database inventory, file and SHA-256")
            raise BackupManifestError(message)
        facts = self.database_inventory
        if hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest() != self.database_inventory_sha256:
            raise BackupManifestError("Database inventory SHA-256 differs from its serialized facts")
        if facts.source_database != self.postgres.source_database:
            raise BackupManifestError("Database inventory source database differs from PostgreSQL archive")
        if facts.postgres_snapshot_id is not None and facts.postgres_snapshot_id != self.postgres.snapshot_id:
            raise BackupManifestError("Database inventory exported snapshot differs from PostgreSQL archive")
        if facts.checkpoint_schema != self.closure.checkpoint_schema or self.closure.session_id not in facts.session_ids:
            raise BackupManifestError("Database inventory does not contain the selected checkpoint scope")
        if any(item.status == "present" for item in facts.local_file_references) and self.local_file_archive is None:
            raise BackupManifestError("Manifest requires a local file archive for present inventory files")
        if any(item.status == "present" for item in facts.runner_artifact_references) and self.runner_archive is None:
            raise BackupManifestError("Manifest requires a Runner archive for present Runner local artifacts")
        bindings = [binding for binding in facts.runtime_bindings if binding.fingerprint == self.closure.binding_fingerprint
            and binding.thread_id == self.closure.thread_id and binding.session_id == self.closure.session_id]
        scopes = [scope for scope in facts.checkpoint_scopes if scope.thread_id == self.closure.thread_id
            and scope.checkpoint_namespace == self.closure.latest_checkpoint_namespace]
        if len(bindings) != 1 or len(scopes) != 1 or scopes[0].binding_id != bindings[0].binding_id:
            raise BackupManifestError("Database inventory does not contain the selected checkpoint binding")
        scope = scopes[0]
        chain, current = set(), self.closure.latest_checkpoint_id
        while current:
            if current in chain or current not in scope.checkpoint_parents:
                raise BackupManifestError("Database inventory selected checkpoint ancestor chain is incomplete")
            chain.add(current)
            current = scope.checkpoint_parents[current]
        if chain != set(self.closure.checkpoint_ids) or scope.checkpoint_parents[self.closure.latest_checkpoint_id] != self.closure.latest_parent_checkpoint_id:
            raise BackupManifestError("Database inventory selected checkpoint chain differs from closure")
        if not set(self.closure.checkpoint_blob_keys).issubset({f"{item.channel}:{item.version}" for item in scope.blobs}):
            raise BackupManifestError("Database inventory omits selected checkpoint blobs")
        if not set(self.closure.checkpoint_write_keys).issubset({
            f"{item.checkpoint_id}:{item.task_path}:{item.task_id}:{item.index}:{item.channel}" for item in scope.writes}):
            raise BackupManifestError("Database inventory omits selected checkpoint pending writes")
        if any(item not in facts.model_evidence_objects for item in self.closure.model_evidence_objects):
            raise BackupManifestError("Database inventory omits selected closure model references")
        if any(item not in facts.tool_artifact_references for item in self.closure.tool_artifact_references):
            raise BackupManifestError("Database inventory omits selected closure ToolArtifact references")

    def required_quiescence_components(self) -> frozenset[str]:
        components = {"postgres", "mysql", "redis"}
        if self.object_archive is not None:
            components.add("object_storage")
        if self.runner_archive is not None:
            components.add("runner")
        if self.local_file_archive is not None:
            components.add("local_files")
        return frozenset(components)

    def validate_quiescence_evidence(self, evidence: FrameworkBackupQuiescenceEvidence) -> None:
        if self.schema_version != 3:
            raise BackupManifestError("Quiescence evidence requires manifest schema version 3")
        if set(evidence.components) != self.required_quiescence_components():
            raise BackupManifestError("Quiescence evidence scope differs from manifest archives")


def write_backup_manifest(destination: Path, manifest: FrameworkBackupManifest) -> str:
    """Publish one immutable manifest JSON file and return its SHA-256."""

    manifest = FrameworkBackupManifest.model_validate(manifest)
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Backup manifest destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Backup manifest destination directory does not exist")

    payload = manifest.model_dump_json(indent=2).encode("utf-8")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".framework-manifest-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, destination)
        digest = hashlib.sha256(payload).hexdigest()
        LOGGER.info("framework_backup_manifest_published")
        return digest
    except Exception as exc:
        LOGGER.error("framework_backup_manifest_publish_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def verify_backup_manifest(path: Path) -> FrameworkBackupManifest:
    """Verify manifest JSON and every declared local archive byte sequence."""

    manifest, _ = verify_backup_manifest_with_digest(path)
    return manifest


def verify_backup_manifest_with_digest(path: Path) -> tuple[FrameworkBackupManifest, str]:
    """Return the verified manifest and the digest of the bytes parsed."""
    path = Path(path)
    raw = path.read_bytes()
    manifest = FrameworkBackupManifest.model_validate_json(raw.decode("utf-8-sig"))
    root = path.parent.resolve()

    def local_file(name: str, label: str) -> Path:
        candidate = (root / name).resolve()
        if root not in candidate.parents or not candidate.is_file():
            raise ValueError(f"{label} file is missing or outside the manifest directory")
        return candidate

    closure_path = local_file(manifest.closure_file, "Closure")
    closure_bytes = closure_path.read_bytes()
    if hashlib.sha256(closure_bytes).hexdigest() != manifest.closure_sha256:
        raise ValueError("Closure file SHA-256 differs from manifest")
    FrameworkBackupClosure.model_validate_json(closure_bytes)
    if manifest.database_inventory is not None:
        inventory_bytes = local_file(manifest.database_inventory_file, "Database inventory").read_bytes()
        if hashlib.sha256(inventory_bytes).hexdigest() != manifest.database_inventory_sha256:
            raise BackupManifestError("Database inventory file SHA-256 differs from manifest")
        FrameworkDatabaseBackupInventory.model_validate_json(inventory_bytes)
    if manifest.schema_version == 3:
        evidence_path = local_file(manifest.quiescence_evidence_file, "Quiescence evidence")
        evidence_bytes = evidence_path.read_bytes()
        if hashlib.sha256(evidence_bytes).hexdigest() != manifest.quiescence_evidence_sha256:
            raise BackupManifestError("Quiescence evidence file SHA-256 differs from manifest")
        evidence = FrameworkBackupQuiescenceEvidence.model_validate_json(evidence_bytes)
        manifest.validate_quiescence_evidence(evidence)

    archives = (
        (manifest.postgres_file, manifest.postgres.archive_sha256, manifest.postgres.size_bytes, "PostgreSQL archive"),
        (manifest.mysql_file, manifest.mysql.archive_sha256, manifest.mysql.size_bytes, "MySQL archive"),
        (manifest.redis_file, manifest.redis.archive_sha256, manifest.redis.size_bytes, "Redis archive"),
    )
    if manifest.object_archive is not None:
        archives += ((manifest.object_archive_file, manifest.object_archive.archive_sha256,
            manifest.object_archive.size_bytes, "Object archive"),)
    if manifest.runner_archive is not None:
        archives += ((manifest.runner_archive_file, manifest.runner_archive.archive_sha256,
            manifest.runner_archive.size_bytes, "Runner archive"),)
    if manifest.local_file_archive is not None:
        archives += ((manifest.local_file_archive_file, manifest.local_file_archive.archive_sha256,
            manifest.local_file_archive.size_bytes, "Local file archive"),)
    for filename, expected_sha256, expected_size, label in archives:
        actual = local_file(filename, label)
        content = actual.read_bytes()
        if len(content) != expected_size or hashlib.sha256(content).hexdigest() != expected_sha256:
            raise ValueError(f"{label} differs from manifest")
    if manifest.object_archive is not None:
        inventory = validate_framework_object_archive(
            local_file(manifest.object_archive_file, "Object archive"), manifest.object_archive)
        by_uri = {item.storage_uri: item for item in inventory.objects}
        if set(by_uri) != set(manifest.external_object_uris):
            raise BackupManifestError("Object archive URI inventory differs from closure")
        for label, expected in backup_object_references(manifest.object_reference_inventory):
            actual = by_uri[expected.storage_uri]
            if (actual.sha256, actual.size_bytes) != (expected.sha256, expected.size_bytes):
                origin = "closure" if label == "model" else "inventory"
                raise BackupManifestError(f"Object archive {label} bytes differ from {origin} reference")
    if manifest.runner_archive is not None:
        runner_manifest = validate_runner_archive(
            local_file(manifest.runner_archive_file, "Runner archive"),
            manifest.runner_archive,
            reconciliation_references=manifest.database_inventory.runner_reconciliation_references
                if manifest.database_inventory is not None else (),
        )
        if manifest.database_inventory is not None:
            match_runner_archive_artifact_references(
                runner_manifest, manifest.database_inventory.runner_artifact_references)
    if manifest.local_file_archive is not None:
        local_manifest = validate_local_file_archive(
            local_file(manifest.local_file_archive_file, "Local file archive"),
            manifest.local_file_archive,
        )
        if manifest.database_inventory is not None:
            try:
                match_local_file_archive_references(local_manifest, manifest.database_inventory.local_file_references)
            except ValueError as exc:
                raise BackupManifestError(str(exc)) from exc
    return manifest, hashlib.sha256(raw).hexdigest()


def audit_backup_manifest(path: Path, *, require_quiescence: bool = False) -> FrameworkBackupManifestAudit:
    """Verify a manifest and report whether producer quiescence is attested.

    v1/v2 manifests remain readable and restore-compatible, but they cannot be
    reported as deployment-ready because their format has no cross-store
    quiescence evidence. This function never writes, deletes or contacts a
    service; ``require_quiescence`` is an explicit operator gate.
    """

    manifest, digest = verify_backup_manifest_with_digest(path)
    return summarize_backup_manifest(manifest, digest, require_quiescence=require_quiescence)


def summarize_backup_manifest(
    manifest: FrameworkBackupManifest, digest: str, *, require_quiescence: bool = False,
) -> FrameworkBackupManifestAudit:
    status = "attested" if manifest.schema_version == 3 else "unverified"
    issues = () if status == "attested" else ("producer_quiescence_unverified",)
    if require_quiescence and status != "attested":
        raise BackupManifestError("Manifest lacks schema v3 producer quiescence evidence")
    return FrameworkBackupManifestAudit(
        manifest_id=manifest.manifest_id,
        manifest_sha256=digest,
        quiescence_status=status,
        issues=issues,
    )
