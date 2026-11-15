"""Private archives of explicitly declared RustFS references, not a scheduler.

The operator must quiesce producers and retain the database/release recovery
point separately. This module neither discovers a complete cross-store closure
nor changes persisted URIs. Existing buckets and credentials are prepared by
the deployment; runtime workers do not receive new maintenance permissions.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import tempfile
from typing import Literal
import zipfile

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.framework_model_call import FrameworkModelObject


logger = logging.getLogger(__name__)


class ObjectBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    object_count: int = Field(gt=0, strict=True)


class ObjectBackupItem(FrameworkModelObject):
    """Maintenance bytes may be empty; model-ledger evidence remains nonempty."""

    size_bytes: int = Field(ge=0, strict=True)


class _Entry(ObjectBackupItem):
    content_type: str = Field(min_length=1)


class _Manifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2] = 1
    objects: tuple[_Entry, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_zero_size_contract(self):
        if self.schema_version == 1 and any(value.size_bytes == 0 for value in self.objects):
            raise ValueError("Object archive v1 has no empty-object contract")
        return self


def _same_bytes(content, expected):
    if len(content) != expected.size_bytes or hashlib.sha256(content).hexdigest() != expected.sha256:
        raise ValueError("Object content differs from its declared reference")


def _same_object(observed, expected):
    _same_bytes(observed["content"], expected)
    if observed["content_type"] != expected.content_type:
        raise ValueError("Object content type differs from its archive")


async def backup_framework_objects(storage, references, destination: Path) -> ObjectBackupReference:
    """Archive declared immutable bytes; failed capture never publishes a file.

    No upstream counterpart (checked: project release/PG archives, fixed S3
    GetObject/PutObject API, NavOp backup proposal): S3 has no archive format for
    this project's original URI plus SHA/size contract. Reuse the existing
    content-addressed ZIP publication pattern, without copying its DB design.
    """
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Object backup destination already exists")
    selected = {}
    for value in references:
        value = ObjectBackupItem.model_validate(value.model_dump() if isinstance(value, BaseModel) else value)
        if value.storage_uri in selected and selected[value.storage_uri] != value:
            raise ValueError("Conflicting object references for the same URI")
        selected[value.storage_uri] = value
    if not selected:
        raise ValueError("Object backup requires explicit references")
    version = 2 if any(value.size_bytes == 0 for value in selected.values()) else 1
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".framework-objects-", delete=False) as stream:
            temporary = Path(stream.name)
            entries, written = [], set()
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for uri, value in sorted(selected.items()):
                    observed = await storage.read_object_uri(uri)
                    _same_bytes(observed["content"], value)
                    entries.append(_Entry(**value.model_dump(), content_type=observed["content_type"]))
                    if value.sha256 not in written:
                        await asyncio.to_thread(archive.writestr, "objects/" + value.sha256, observed["content"])
                        written.add(value.sha256)
                archive.writestr("manifest.json", _Manifest(schema_version=version, objects=tuple(entries)).model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            reference = ObjectBackupReference(schema_version=version, archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size, object_count=len(entries))
        os.link(temporary, destination)
        logger.info("framework_object_backup_created", extra=reference.model_dump())
        return reference
    except Exception as exc:
        logger.error("framework_object_backup_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _verify_archive(archive, reference):
    manifest = _Manifest.model_validate_json(archive.read("manifest.json"))
    if manifest.schema_version != reference.schema_version:
        raise ValueError("Object archive version differs from its reference")
    names = archive.namelist()
    uris = [value.storage_uri for value in manifest.objects]
    if (len(uris) != len(set(uris)) or len(uris) != reference.object_count
        or len(names) != len(set(names))
        or set(names) != {"manifest.json", *("objects/" + value.sha256 for value in manifest.objects)}):
        raise ValueError("Object archive inventory differs from its reference")
    # Validate every member before any remote write, then check the bytes again
    # as each object is consumed. No extraction or archive-controlled paths.
    for value in manifest.objects:
        with archive.open("objects/" + value.sha256) as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if digest != value.sha256 or archive.getinfo("objects/" + value.sha256).file_size != value.size_bytes:
            raise ValueError("Archived object differs from its declared reference")
    return manifest


async def restore_framework_objects(storage, path: Path, reference: ObjectBackupReference) -> dict[str, int]:
    """Restore exact missing URIs; compare existing bytes and never replace them.

    Integrity is not authenticity. A trusted operator supplies the archive and
    endpoint; valid partial writes remain visible and can be verified on rerun.
    No rollback deletes, fallback overwrites or provider calls are performed.
    """
    reference = ObjectBackupReference.model_validate(reference)
    result = {"created": 0, "existing": 0}
    try:
        with Path(path).open("rb") as stream:
            if (os.fstat(stream.fileno()).st_size != reference.size_bytes
                or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
                raise ValueError("Object archive differs from its backup reference")
            stream.seek(0)
            with zipfile.ZipFile(stream) as archive:
                manifest = await asyncio.to_thread(_verify_archive, archive, reference)
                for value in manifest.objects:
                    content = await asyncio.to_thread(archive.read, "objects/" + value.sha256)
                    _same_bytes(content, value)
                    created = await storage.restore_object_uri_if_absent(value.storage_uri,
                        content=content, content_type=value.content_type)
                    actual = await storage.read_object_uri(value.storage_uri)
                    _same_object(actual, value)
                    result["created" if created else "existing"] += 1
        logger.info("framework_object_backup_restored", extra={**reference.model_dump(),
            "created_count": result["created"], "existing_count": result["existing"]})
        return result
    except Exception as exc:
        logger.error("framework_object_restore_failed", extra={"created_count": result["created"],
            "existing_count": result["existing"], "error_type": type(exc).__name__,
            "archive_sha256": reference.archive_sha256})
        raise


def validate_framework_object_archive(path: Path, reference: ObjectBackupReference):
    """Validate object archive bytes and members without contacting storage."""

    reference = ObjectBackupReference.model_validate(reference)
    with Path(path).open("rb") as stream:
        if (os.fstat(stream.fileno()).st_size != reference.size_bytes
            or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
            raise ValueError("Object archive differs from its backup reference")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            return _verify_archive(archive, reference)


async def validate_framework_object_restore_target(storage, path: Path, reference: ObjectBackupReference) -> None:
    """Read declared targets before any store writes; retain conditional writes.

    This observation cannot fence concurrent writers. Restore still verifies
    every object after the existing atomic IfNoneMatch operation.
    """
    inspected = 0
    try:
        manifest = await asyncio.to_thread(validate_framework_object_archive, path, reference)
        for value in manifest.objects:
            observed = await storage.read_object_uri_if_exists(value.storage_uri)
            if observed is not None:
                _same_object(observed, value)
            inspected += 1
        logger.info("framework_object_restore_target_validated", extra={"object_count": inspected})
    except Exception as exc:
        logger.error("framework_object_restore_target_rejected", extra={
            "object_count": inspected, "error_type": type(exc).__name__})
        raise
