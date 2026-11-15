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

from src.runtime.framework_consistent_backup import FrameworkBackupClosure, assert_backup_closure_complete
from src.runtime.framework_mysql_backup import MySQLBackupReference
from src.runtime.framework_object_backup import ObjectBackupReference, validate_framework_object_archive
from src.runtime.framework_postgres_backup import PostgresBackupReference
from src.runtime.framework_redis_backup import RedisBackupReference


LOGGER = logging.getLogger(__name__)


class BackupManifestError(ValueError):
    """The independent archive references cannot form one recovery point."""


class FrameworkBackupManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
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

    @field_validator("closure_file", "object_archive_file")
    @classmethod
    def relative_file(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._/-]*", value)
            or value.startswith("/") or any(part == ".." for part in value.split("/"))):
            raise BackupManifestError("Manifest file names must be relative")
        return value

    @property
    def external_object_uris(self) -> tuple[str, ...]:
        uris = {item.reference.storage_uri for item in self.closure.model_evidence_objects}
        uris.update(item.path for item in self.closure.tool_artifact_references
            if item.path.startswith("rustfs://"))
        return tuple(sorted(uris))

    @property
    def external_object_count(self) -> int:
        return len(self.external_object_uris)

    @model_validator(mode="after")
    def validate_recovery_point(self):
        # Match the capture/publish gate for caller-supplied closure JSON too.
        assert_backup_closure_complete(self.closure)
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
        return self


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

    path = Path(path)
    manifest = FrameworkBackupManifest.model_validate_json(path.read_text(encoding="utf-8-sig"))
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

    archives = (
        (manifest.postgres_file, manifest.postgres.archive_sha256, manifest.postgres.size_bytes, "PostgreSQL archive"),
        (manifest.mysql_file, manifest.mysql.archive_sha256, manifest.mysql.size_bytes, "MySQL archive"),
        (manifest.redis_file, manifest.redis.archive_sha256, manifest.redis.size_bytes, "Redis archive"),
    )
    if manifest.object_archive is not None:
        archives += ((manifest.object_archive_file, manifest.object_archive.archive_sha256,
            manifest.object_archive.size_bytes, "Object archive"),)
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
        for item in manifest.closure.model_evidence_objects:
            expected = item.reference
            actual = by_uri[expected.storage_uri]
            if (actual.sha256, actual.size_bytes) != (expected.sha256, expected.size_bytes):
                raise BackupManifestError("Object archive model bytes differ from closure reference")
    return manifest
