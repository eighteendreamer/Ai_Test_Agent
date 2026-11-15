"""Archive explicitly observed local ToolArtifact files for maintenance recovery."""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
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
    identities = [item.artifact_id for item in manifest.files]
    if (len(manifest.files) != reference.file_count or len(members) != len(set(members))
        or len(identities) != len(set(identities))
        or len(archive.namelist()) != len(set(archive.namelist()))
        or set(archive.namelist()) != {"manifest.json", *members}):
        raise ValueError("Local artifact archive inventory differs from its backup reference")
    for item in manifest.files:
        content = archive.read(item.member_name)
        if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
            raise ValueError("Local artifact archive member differs from its reference")
    return manifest


def match_local_file_archive_references(manifest: _LocalFileManifest,
    references: Sequence[FrameworkLocalFileReference]) -> dict[str, FrameworkLocalFileReference]:
    """Bind archive members to frozen inventory facts, never guess a path."""
    originals = {}
    for item in references:
        if item.status != "present":
            continue
        item = _validate_reference(item)
        if item.artifact_id in originals:
            raise ValueError("Local file inventory contains a duplicate artifact identity")
        originals[item.artifact_id] = item
    if {item.artifact_id for item in manifest.files} != set(originals):
        raise ValueError("Local file archive inventory differs from database inventory")
    for item in manifest.files:
        original = originals[item.artifact_id]
        if (item.sha256, item.size_bytes, item.source_name) != (
            original.sha256, original.size_bytes, Path(original.path).name
        ):
            raise ValueError("Local file archive identity differs from database inventory")
    return originals


def _validate_artifact_destinations(destination_root: Path, manifest: _LocalFileManifest, destinations) -> dict[str, Path]:
    if destinations is None:
        return {}
    if not isinstance(destinations, Mapping) or set(destinations) != {item.artifact_id for item in manifest.files}:
        raise ValueError("Local artifact destinations must cover every archived artifact")
    targets: dict[str, Path] = {}
    seen: set[Path] = set()
    entries = {item.artifact_id: item for item in manifest.files}
    for artifact_id, raw_target in destinations.items():
        if not isinstance(artifact_id, str) or not isinstance(raw_target, (str, Path)):
            raise ValueError("Local artifact destination mapping is invalid")
        target = Path(raw_target).expanduser().resolve()
        if destination_root not in target.parents:
            raise ValueError("Local artifact destination escapes destination root")
        if target.name != entries[artifact_id].source_name:
            raise ValueError("Local artifact destination name differs from archive member")
        if target in seen:
            raise ValueError("Local artifact destinations must be unique")
        seen.add(target)
        targets[artifact_id] = target
    return targets


def _restore_targets(manifest: _LocalFileManifest, destination_root: Path,
    originals: Sequence[FrameworkLocalFileReference] | None, artifact_destinations=None,
) -> tuple[tuple[_LocalFileEntry, Path], ...]:
    frozen = match_local_file_archive_references(manifest, originals) if originals is not None else None
    mapped = _validate_artifact_destinations(destination_root, manifest, artifact_destinations)
    targets = []
    identities = {}
    for item in manifest.files:
        target = (mapped.get(item.artifact_id)
            or (Path(frozen[item.artifact_id].path) if frozen is not None
                else destination_root / item.artifact_id / item.source_name)).resolve()
        if destination_root not in target.parents:
            raise ValueError("Local artifact restore target escapes destination root")
        identity = (item.sha256, item.size_bytes)
        if target in identities and identities[target] != identity:
            raise ValueError("Local artifact restore targets have conflicting content")
        identities[target] = identity
        targets.append((item, target))
    for target in identities:
        for parent in target.parents:
            if parent == destination_root:
                break
            if parent in identities or (parent.exists() and not parent.is_dir()):
                raise ValueError("Local artifact restore target has a conflicting parent")
    return tuple(targets)


async def backup_local_files(references: Sequence[FrameworkLocalFileReference], destination: Path) -> LocalFileBackupReference:
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Local artifact backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Local artifact backup destination directory does not exist")
    selected = [_validate_reference(value) for value in references]
    if not selected:
        raise ValueError("Local artifact backup requires explicit references")
    identities = {item.artifact_id for item in selected}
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


async def validate_local_file_restore_target(path: Path, reference: LocalFileBackupReference, destination_root: Path,
    *, originals: Sequence[FrameworkLocalFileReference] | None = None, artifact_destinations=None) -> None:
    destination_root = Path(destination_root).expanduser().resolve()
    if not destination_root.is_dir():
        raise FileNotFoundError("Local artifact restore destination root does not exist")
    manifest = validate_local_file_archive(path, reference)
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        for item, target in _restore_targets(manifest, destination_root, originals, artifact_destinations):
            if target.exists() and target.read_bytes() != archive.read(item.member_name):
                raise ValueError("Existing local artifact restore target differs")


async def restore_local_files(path: Path, reference: LocalFileBackupReference, destination_root: Path,
    *, originals: Sequence[FrameworkLocalFileReference] | None = None, artifact_destinations=None) -> dict[str, int]:
    await validate_local_file_restore_target(path, reference, destination_root, originals=originals,
        artifact_destinations=artifact_destinations)
    destination_root = Path(destination_root).expanduser().resolve()
    manifest = validate_local_file_archive(path, reference)
    result = {"created": 0, "existing": 0}
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        for item, target in _restore_targets(manifest, destination_root, originals, artifact_destinations):
            target.parent.mkdir(parents=True, exist_ok=True)
            content = await asyncio.to_thread(archive.read, item.member_name)
            if target.exists():
                if target.read_bytes() != content:
                    raise ValueError("Existing local artifact restore target differs")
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
