"""Archive explicit compatibility Runner state and journal files.

This is an operator maintenance path.  It does not discover Runner files,
stop a Runner, or grant a runtime Worker filesystem permissions.  Callers must
quiesce producers for a cross-store recovery point. Changing JSON is rejected;
SQLite journals use their committed database snapshot, including WAL pages.
"""
from __future__ import annotations

import asyncio
from collections import Counter, defaultdict
from collections.abc import Mapping
from contextlib import closing
import hashlib
import logging
import math
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat
import tempfile
from time import monotonic
from typing import Literal, Sequence
import zipfile

from pydantic import BaseModel, ConfigDict, Field, model_validator


LOGGER = logging.getLogger(__name__)

_SOURCE_KINDS = ("server_state", "runner_journal", "runner_artifact")
_SAFE_NAME = re.compile(r"^[^/\\\x00]+$")


class RunnerBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    file_count: int = Field(gt=0, strict=True)


class _RunnerBackupFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_kind: Literal["server_state", "runner_journal", "runner_artifact"]
    artifact_id: str | None = Field(default=None, min_length=1)
    source_name: str = Field(min_length=1)
    member_name: str = Field(pattern=r"^files/[0-9]{4}\.bin$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(ge=0, strict=True)

    @model_validator(mode="after")
    def validate_names(self):
        if not _SAFE_NAME.fullmatch(self.source_name) or self.source_name in {".", ".."}:
            raise ValueError("Runner backup source name must be a single safe path component")
        if (self.source_kind == "runner_artifact") != (self.artifact_id is not None):
            raise ValueError("Runner artifact archive members require an artifact identity")
        return self


class _RunnerBackupManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    files: tuple[_RunnerBackupFile, ...] = Field(min_length=1)


def _fingerprint(stat_result):
    return (
        stat_result.st_dev,
        stat_result.st_ino,
        stat_result.st_size,
        stat_result.st_mtime_ns,
        stat_result.st_ctime_ns,
    )


def _read_stable_file(path: Path) -> tuple[bytes, str, int]:
    path = Path(path).expanduser().resolve()
    before = path.stat()
    if not path.is_file():
        raise ValueError("Runner backup source is not a regular file")
    with path.open("rb") as stream:
        opened = os.fstat(stream.fileno())
        content = stream.read()
        after_read = os.fstat(stream.fileno())
    after = path.stat()
    if len({
        _fingerprint(before),
        _fingerprint(opened),
        _fingerprint(after_read),
        _fingerprint(after),
    }) != 1:
        raise ValueError("Runner backup source changed during read")
    return content, hashlib.sha256(content).hexdigest(), len(content)


def _read_journal_snapshot(path: Path, staging_root: Path, timeout: float) -> tuple[bytes, str, int]:
    """Read committed SQLite pages, including WAL, without checkpointing source.

    Python 3.11 Connection.backup uses SQLite's snapshot/locking protocol;
    filesystem stat stability cannot prove completeness of a WAL database.
    https://docs.python.org/3.11/library/sqlite3.html#sqlite3.Connection.backup
    """
    before = path.stat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("Runner journal source is not a regular file")
    deadline = monotonic() + timeout

    def progress(status, remaining, total):
        if monotonic() >= deadline:
            raise TimeoutError("Runner SQLite snapshot exceeded its backup deadline")

    with tempfile.TemporaryDirectory(dir=staging_root, prefix=".framework-runner-sqlite-") as raw:
        snapshot_path = Path(raw) / "snapshot.sqlite3"
        # as_uri encodes #/? in an explicit filename. mode=ro never creates a
        # missing source or repairs/forces a source checkpoint or journal mode.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)) as source:
            source.execute("PRAGMA query_only=ON")
            source.execute("BEGIN")
            source.execute("SELECT name FROM sqlite_master LIMIT 1").fetchall()
            with closing(sqlite3.connect(snapshot_path)) as snapshot:
                source.backup(snapshot, pages=256, progress=progress, sleep=.05)
                # Only the private copy is normalized to a standalone main
                # file so restoring it does not require source WAL sidecars.
                snapshot.execute("PRAGMA journal_mode=DELETE").fetchall()
                if snapshot.execute("PRAGMA quick_check").fetchall() != [("ok",)]:
                    raise ValueError("Runner SQLite snapshot failed its integrity check")
        result = _read_stable_file(snapshot_path)
        LOGGER.info("framework_runner_journal_snapshot_created", extra={
            "filesystem_boundary": "sqlite_snapshot", "size_bytes": result[2],
        })
        return result


def _validate_sources(sources: Sequence[tuple[str, Path]]) -> tuple[tuple[str, Path], ...]:
    values = []
    identities = set()
    for source_kind, raw_path in sources:
        if source_kind not in _SOURCE_KINDS:
            raise ValueError("Unsupported Runner backup source kind")
        path = Path(raw_path).expanduser().resolve()
        identity = (source_kind, path.name)
        if identity in identities:
            raise ValueError("Runner backup source names must be unique per kind")
        identities.add(identity)
        if not _SAFE_NAME.fullmatch(path.name) or path.name in {".", ".."}:
            raise ValueError("Runner backup source name must be a single safe path component")
        values.append((source_kind, path))
    if not values:
        raise ValueError("Runner backup requires explicit source files")
    return tuple(values)


def _validate_artifact_references(references) -> tuple[tuple[str, Path, str], ...]:
    values = []
    identities = set()
    for reference in references:
        if reference.status != "present" or not reference.local_path:
            raise ValueError("Runner local artifact must be a complete present observation")
        if reference.artifact_id in identities:
            raise ValueError("Runner local artifact identities must be unique")
        path = Path(reference.local_path).expanduser().resolve()
        if not _SAFE_NAME.fullmatch(path.name) or path.name in {".", ".."}:
            raise ValueError("Runner local artifact source name must be a single safe path component")
        identities.add(reference.artifact_id)
        if reference.sha256 is None or reference.size_bytes is None:
            raise ValueError("Runner local artifact must include SHA-256 and size")
        values.append((reference.artifact_id, path, reference.source_kind,
            reference.sha256, reference.size_bytes))
    return tuple(values)


def _validate_manifest(archive: zipfile.ZipFile, reference: RunnerBackupReference) -> _RunnerBackupManifest:
    try:
        manifest = _RunnerBackupManifest.model_validate_json(archive.read("manifest.json"))
    except (KeyError, ValueError, zipfile.BadZipFile) as exc:
        raise ValueError("Runner archive manifest is invalid") from exc
    names = archive.namelist()
    members = [item.member_name for item in manifest.files]
    if (
        len(manifest.files) != reference.file_count
        or len(names) != len(set(names))
        or len(members) != len(set(members))
        or set(names) != {"manifest.json", *members}
    ):
        raise ValueError("Runner archive inventory differs from its backup reference")
    for item in manifest.files:
        with archive.open(item.member_name) as stream:
            content = stream.read()
        if len(content) != item.size_bytes or hashlib.sha256(content).hexdigest() != item.sha256:
            raise ValueError("Runner archived file differs from its declared reference")
    return manifest


async def backup_runner_files(
    sources: Sequence[tuple[str, Path]], destination: Path, *, timeout: float = 30.0,
    artifact_references=(),
) -> RunnerBackupReference:
    """Publish JSON bytes and committed SQLite snapshots of explicit sources."""

    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Runner SQLite backup timeout must be finite and positive")
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("Runner backup destination already exists")
    if not destination.parent.is_dir():
        raise FileNotFoundError("Runner backup destination directory does not exist")
    selected = _validate_sources(sources)
    artifacts = _validate_artifact_references(artifact_references)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent, prefix=".framework-runner-", delete=False
        ) as stream:
            temporary = Path(stream.name)
            entries: list[_RunnerBackupFile] = []
            with zipfile.ZipFile(stream, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for index, (source_kind, path) in enumerate(selected):
                    if source_kind == "runner_journal":
                        content, digest, size = await asyncio.to_thread(
                            _read_journal_snapshot, path, destination.parent, timeout
                        )
                    else:
                        content, digest, size = await asyncio.to_thread(_read_stable_file, path)
                    member_name = f"files/{index:04d}.bin"
                    entries.append(
                        _RunnerBackupFile(
                            source_kind=source_kind,
                            source_name=path.name,
                            artifact_id=None,
                            member_name=member_name,
                            sha256=digest,
                            size_bytes=size,
                        )
                    )
                    archive.writestr(member_name, content)
                for artifact_id, path, _source_kind, expected_digest, expected_size in artifacts:
                    content, digest, size = await asyncio.to_thread(_read_stable_file, path)
                    if (digest, size) != (expected_digest, expected_size):
                        raise ValueError("Runner local artifact source differs from its observed reference")
                    member_name = f"files/{len(entries):04d}.bin"
                    entries.append(_RunnerBackupFile(
                        source_kind="runner_artifact", artifact_id=artifact_id,
                        source_name=path.name, member_name=member_name,
                        sha256=digest, size_bytes=size))
                    archive.writestr(member_name, content)
                manifest = _RunnerBackupManifest(files=tuple(entries))
                archive.writestr("manifest.json", manifest.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            reference = RunnerBackupReference(
                archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size,
                file_count=len(entries),
            )
        os.link(temporary, destination)
        LOGGER.info("framework_runner_backup_created", extra={"file_count": reference.file_count})
        return reference
    except Exception as exc:
        LOGGER.error("framework_runner_backup_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _match_runner_archive_reconciliation(archive, manifest, references):
    from src.runtime.framework_database_backup_inventory import (
        capture_runner_reconciliation_references, runner_references_requiring_preservation,
    )

    expected = defaultdict(list)
    for item in runner_references_requiring_preservation(references):
        expected[(item.source_kind, Path(item.source_path).name)].append(item)
    if not expected:
        return
    members = defaultdict(list)
    for item in manifest.files:
        members[(item.source_kind, item.source_name)].append(item)

    def facts(items):
        return Counter(ref.model_dump_json(exclude={"source_path"}) for ref in items)

    for identity, observations in expected.items():
        files = members[identity]
        if len(files) != 1 or len({item.source_path for item in observations}) != 1:
            raise ValueError("Runner archive reconciliation differs from database inventory source files")
        item = files[0]
        # Read the verified member using the same parsers as the original inventory.
        # Use a fixed filename in a private directory for the verified member.
        with tempfile.TemporaryDirectory(prefix="qa-runner-reconciliation-") as directory:
            snapshot = Path(directory) / "source"
            with archive.open(item.member_name) as source, snapshot.open("xb") as target:
                shutil.copyfileobj(source, target)
            if item.source_kind == "runner_journal":
                actual = capture_runner_reconciliation_references(journal_paths=(snapshot,))
            else:
                actual = capture_runner_reconciliation_references(state_paths=(snapshot,))
        if facts(runner_references_requiring_preservation(actual)) != facts(observations):
            raise ValueError("Runner archive reconciliation differs from database inventory task facts")


def validate_runner_archive(
    path: Path, reference: RunnerBackupReference, *, reconciliation_references=(),
) -> _RunnerBackupManifest:
    """Validate archive bytes, members and recorded unfinished Runner identities."""

    reference = RunnerBackupReference.model_validate(reference)
    with Path(path).open("rb") as stream:
        if (
            os.fstat(stream.fileno()).st_size != reference.size_bytes
            or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256
        ):
            raise ValueError("Runner archive differs from its backup reference")
        stream.seek(0)
        with zipfile.ZipFile(stream) as archive:
            manifest = _validate_manifest(archive, reference)
            _match_runner_archive_reconciliation(archive, manifest, reconciliation_references)
            return manifest


def match_runner_archive_artifact_references(manifest: _RunnerBackupManifest, references) -> None:
    """Bind Runner archive artifact members to frozen inventory identities."""
    expected = {item.artifact_id: item for item in references if item.status == "present"}
    actual = {item.artifact_id: item for item in manifest.files if item.source_kind == "runner_artifact"}
    if set(actual) != set(expected):
        raise ValueError("Runner archive local artifact inventory differs from database inventory")
    for artifact_id, item in actual.items():
        source = expected[artifact_id]
        if (item.source_name, item.sha256, item.size_bytes) != (
            Path(source.local_path).name, source.sha256, source.size_bytes):
            raise ValueError("Runner archive local artifact identity differs from database inventory")


def _validate_artifact_destinations(destination_root: Path, references, destinations) -> dict[str, Path]:
    if destinations is None:
        return {}
    if not isinstance(destinations, Mapping):
        raise ValueError("Runner artifact destinations must be a mapping")
    present = {reference.artifact_id: reference for reference in references if reference.status == "present"}
    if set(destinations) != set(present):
        raise ValueError("Runner artifact destinations must cover every present artifact")
    targets: dict[str, Path] = {}
    seen: set[Path] = set()
    for artifact_id, raw_target in destinations.items():
        if not isinstance(artifact_id, str) or not artifact_id or not isinstance(raw_target, (str, Path)):
            raise ValueError("Runner artifact destination mapping is invalid")
        target = Path(raw_target).expanduser().resolve()
        if destination_root not in target.parents:
            raise ValueError("Runner artifact destination escapes destination root")
        if target in seen:
            raise ValueError("Runner artifact destinations must be unique")
        seen.add(target)
        targets[artifact_id] = target
    return targets


def _restore_target(
    destination_root: Path, item: _RunnerBackupFile, artifact_references=(), artifact_destinations=None,
) -> Path:
    if item.source_kind == "runner_artifact":
        references = {reference.artifact_id: reference for reference in artifact_references}
        reference = references.get(item.artifact_id)
        if reference is None or reference.status != "present" or not reference.local_path:
            raise ValueError("Runner artifact restore requires its frozen local reference")
        target = (artifact_destinations or {}).get(item.artifact_id)
        if target is None:
            target = Path(reference.local_path).expanduser().resolve()
    else:
        target = (destination_root / item.source_kind / item.source_name).resolve()
    if destination_root not in target.parents:
        raise ValueError("Runner restore target escapes destination root")
    if target.name != item.source_name:
        raise ValueError("Runner artifact source name differs from its archive member")
    return target


async def validate_runner_restore_target(
    path: Path, reference: RunnerBackupReference, destination_root: Path, *, artifact_references=(),
    artifact_destinations=None,
) -> None:
    """Check Runner restore targets without creating or replacing files."""

    destination_root = Path(destination_root).expanduser().resolve()
    if not destination_root.is_dir():
        raise FileNotFoundError("Runner restore destination root does not exist")
    destinations = _validate_artifact_destinations(destination_root, artifact_references, artifact_destinations)
    manifest = validate_runner_archive(path, reference)
    with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
        for item in manifest.files:
            target = _restore_target(destination_root, item, artifact_references, destinations)
            if target.exists():
                content = await asyncio.to_thread(archive.read, item.member_name)
                if target.read_bytes() != content:
                    raise ValueError("Existing Runner restore target differs")
    LOGGER.info("framework_runner_restore_target_validated", extra={"file_count": len(manifest.files)})


async def restore_runner_files(
    path: Path, reference: RunnerBackupReference, destination_root: Path, *, artifact_references=(),
    artifact_destinations=None,
) -> dict[str, int]:
    """Restore Runner files below a caller-owned root without overwriting."""

    destination_root = Path(destination_root).expanduser().resolve()
    if not destination_root.is_dir():
        raise FileNotFoundError("Runner restore destination root does not exist")
    reference = RunnerBackupReference.model_validate(reference)
    result = {"created": 0, "existing": 0}
    try:
        await validate_runner_restore_target(path, reference, destination_root,
            artifact_references=artifact_references, artifact_destinations=artifact_destinations)
        destinations = _validate_artifact_destinations(destination_root, artifact_references, artifact_destinations)
        manifest = validate_runner_archive(path, reference)
        with Path(path).open("rb") as stream, zipfile.ZipFile(stream) as archive:
            for item in manifest.files:
                target = _restore_target(destination_root, item, artifact_references, destinations)
                target.parent.mkdir(parents=True, exist_ok=True)
                content = await asyncio.to_thread(archive.read, item.member_name)
                if target.exists():
                    if target.read_bytes() != content:
                        raise ValueError("Existing Runner restore target differs")
                    result["existing"] += 1
                    continue
                temporary: Path | None = None
                try:
                    with tempfile.NamedTemporaryFile(
                        dir=target.parent, prefix=".framework-runner-", delete=False
                    ) as output:
                        temporary = Path(output.name)
                        output.write(content)
                        output.flush()
                        os.fsync(output.fileno())
                    os.link(temporary, target)
                    result["created"] += 1
                finally:
                    if temporary is not None:
                        temporary.unlink(missing_ok=True)
        LOGGER.info("framework_runner_backup_restored", extra={
            "created_count": result["created"], "existing_count": result["existing"],
        })
        return result
    except Exception as exc:
        LOGGER.error("framework_runner_restore_failed", extra={
            "created_count": result["created"],
            "existing_count": result["existing"],
            "error_type": type(exc).__name__,
        })
        raise
