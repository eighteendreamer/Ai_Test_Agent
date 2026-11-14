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

from src.runtime.framework_consistent_backup import FrameworkBackupClosure
from src.runtime.framework_mysql_backup import MySQLBackupReference
from src.runtime.framework_object_backup import ObjectBackupReference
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
