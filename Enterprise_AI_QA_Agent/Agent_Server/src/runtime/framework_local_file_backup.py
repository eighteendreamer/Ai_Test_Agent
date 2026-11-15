"""Archive explicitly observed local ToolArtifact files for maintenance recovery."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Literal, Sequence
import zipfile

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference


LOGGER = logging.getLogger(__name__)
_SAFE_NAME = re.compile(r"^[^/\\\x00]+$")


class LocalFileBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    file_count: int = Field(gt=0, strict=True)


class _LocalFileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    artifact_id: str = Field(min_length=1)
    source_name: str = Field(min_length=1)
    member_name: str = Field(pattern=r"^files/[0-9]{4}\.bin$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def validate_names(self):
        if not _SAFE_NAME.fullmatch(self.artifact_id) or not _SAFE_NAME.fullmatch(self.source_name):
            raise ValueError("Local file identity must use single safe path components")
        return self


class _LocalFileManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    files: tuple[_LocalFileEntry, ...] = Field(min_length=1)


def _fingerprint(value):
    return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)


def _read_stable(path: Path) -> tuple[bytes, str, int]:
    path = Path(path).expanduser().resolve()
    before = path.stat()
    if not path.is_file():
        raise ValueError("Local artifact source is not a regular file")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        content = stream.read()
        after_read = os.fstat(stream.fileno())
    after = path.stat()
    if len({_fingerprint(value) for value in (before, opened, after_read, after)}) != 1:
        raise ValueError("Local artifact source changed during read")
    return content, hashlib.sha256(content).hexdigest(), len(content)


def _validate_reference(value) -> FrameworkLocalFileReference:
    reference = FrameworkLocalFileReference.model_validate(value.model_dump() if isinstance(value, BaseModel) else value)
    if reference.status != "present" or reference.sha256 is None or reference.size_bytes is None:
        raise ValueError(f"Local artifact {reference.artifact_id} is not a complete present observation")
    return reference


def _validate_archive(archive: zipfile.ZipFile, reference: LocalFileBackupReference) -> _LocalFileManifest:
    manifest = _LocalFileManifest.model_validate_json(archive.read("manifest.json"))
    members = [item.member_name for item in manifest.files]
    if (len(manifest.files) != reference.file_count or len(members) != len(set(members))
        or len(archive.namelist()) != len(set(archive.namelist()))
        or set(archive.namelist()) != {"manifest.json", *members}):
        raise ValueError("Local artifact archive inventory differs from its backup reference")
    for item in manifest.files:
        content = archive.read(item.member_name)
        if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
            raise ValueError("Local artifact archive member differs from its reference")
    return manifest


async def backup_local_files(references: Sequence[FrameworkLocalFileReference], destination: Path) -> LocalFileBackupReference:
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Local artifact backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Local artifact backup destination directory does not exist")
    selected = [_validate_reference(value) for value in references]
    if not selected:
        raise ValueError("Local artifact backup requires explicit references")
    identities = {(item.artifact_id, item.path) for item in selected}
    if len(identities) != len(selected):
        raise ValueError("Local artifact references must be unique")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".framework-local-", delete=False) as stream:
            temporary = Path(stream.name)
            entries, contents = [], []
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for index, reference in enumerate(selected):
                    content, digest, size = await asyncio.to_thread(_read_stable, Path(reference.path))
                    if digest != reference.sha256 or size != reference.size_bytes:
                        raise ValueError("Local artifact source differs from its observed reference")
                    entry = _LocalFileEntry(artifact_id=reference.artifact_id, source_name=Path(reference.path).name,
                        member_name=f"files/{index:04d}.bin", sha256=digest, size_bytes=size)
                    entries.append(entry)
                    contents.append(content)
                manifest = _LocalFileManifest(files=tuple(entries))
                for entry, content in zip(entries, contents):
                    archive.writestr(entry.member_name, content)
                archive.writestr("manifest.json", manifest.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            result = LocalFileBackupReference(archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size, file_count=len(entries))
        os.link(temporary, destination)
        LOGGER.info("framework_local_file_backup_created", extra={"file_count": result.file_count})
        return result
    except Exception as exc:
        LOGGER.error("framework_local_file_backup_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def validate_local_file_archive(path: Path, reference: LocalFileBackupReference) -> _LocalFileManifest:
    reference = LocalFileBackupReference.model_validate(reference)
    with Path(path).open("rb") as stream:
        if (os.fstat(stream.fileno()).st_size != reference.size_bytes
            or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
            raise ValueError("Local artifact archive differs from its backup reference")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            return _validate_archive(archive, reference)


async def validate_local_file_restore_target(path: Path, reference: LocalFileBackupReference, destination_root: Path) -> None:
    destination_root = Path(destination_root).expanduser().resolve()
    if not destination_root.is_dir():
        raise FileNotFoundError("Local artifact restore destination root does not exist")
    manifest = validate_local_file_archive(path, reference)
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        for item in manifest.files:
            target = (destination_root / item.artifact_id / item.source_name).resolve()
            if destination_root not in target.parents:
                raise ValueError("Local artifact restore target escapes destination root")
            if target.exists() and target.read_bytes() != archive.read(item.member_name):
                raise ValueError("Existing local artifact restore target differs")


async def restore_local_files(path: Path, reference: LocalFileBackupReference, destination_root: Path) -> dict[str, int]:
    await validate_local_file_restore_target(path, reference, destination_root)
    destination_root = Path(destination_root).expanduser().resolve()
    manifest = validate_local_file_archive(path, reference)
    result = {"created": 0, "existing": 0}
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        for item in manifest.files:
            target = (destination_root / item.artifact_id / item.source_name).resolve()
            target.parent.mkdir(parents=True, exist_ok=True)
            content = await asyncio.to_thread(archive.read, item.member_name)
            if target.exists():
                result["existing"] += 1
                continue
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".framework-local-", delete=False) as output:
                    temporary = Path(output.name)
                    output.write(content)
                    output.flush()
                    os.fsync(output.fileno())
                os.link(temporary, target)
                result["created"] += 1
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
    LOGGER.info("framework_local_file_backup_restored", extra={
        "created_count": result["created"], "existing_count": result["existing"],
    })
    return result
