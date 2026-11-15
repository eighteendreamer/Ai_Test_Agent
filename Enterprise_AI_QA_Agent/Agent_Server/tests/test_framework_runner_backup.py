from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_runner_json_and_sqlite_files_round_trip_without_overwrite(tmp_path):
    from src.runtime.framework_runner_backup import (
        backup_runner_files,
        restore_runner_files,
    )

    state = tmp_path / "runner_state.json"
    journal = tmp_path / "runner.sqlite3"
    state.write_text(json.dumps({"task": "private-state"}), encoding="utf-8")
    journal.write_bytes(b"SQLite format 3\x00journal-private")
    archive = tmp_path / "runner-files.zip"
    reference = await backup_runner_files(
        (("server_state", state), ("runner_journal", journal)), archive
    )
    assert reference.file_count == 2
    with zipfile.ZipFile(archive) as opened:
        manifest = json.loads(opened.read("manifest.json"))
        assert all("tmp_path" not in json.dumps(item) for item in manifest["files"])
        assert {item["source_kind"] for item in manifest["files"]} == {
            "server_state",
            "runner_journal",
        }

    target = tmp_path / "restored"
    target.mkdir()
    assert await restore_runner_files(archive, reference, target) == {
        "created": 2,
        "existing": 0,
    }
    assert (target / "server_state" / state.name).read_bytes() == state.read_bytes()
    assert (target / "runner_journal" / journal.name).read_bytes() == journal.read_bytes()
    assert await restore_runner_files(archive, reference, target) == {
        "created": 0,
        "existing": 2,
    }

    conflict = target / "server_state" / state.name
    conflict.write_bytes(b"different")
    with pytest.raises(ValueError, match="differs"):
        await restore_runner_files(archive, reference, target)
    assert conflict.read_bytes() == b"different"


@pytest.mark.asyncio
async def test_runner_archive_source_change_never_publishes(tmp_path, monkeypatch):
    from src.runtime import framework_runner_backup as backup

    source = tmp_path / "runner_state.json"
    source.write_bytes(b"original")
    destination = tmp_path / "runner-files.zip"
    def changed(path):
        raise ValueError("Runner backup source changed during read")

    monkeypatch.setattr(backup, "_read_stable_file", changed)
    with pytest.raises(ValueError, match="changed"):
        await backup.backup_runner_files((("server_state", source),), destination)
    assert not destination.exists()
    assert not list(tmp_path.glob(".framework-runner-*"))


def test_runner_archive_reference_detects_corruption_before_restore_write(tmp_path):
    from src.runtime.framework_runner_backup import (
        backup_runner_files,
        restore_runner_files,
    )

    source = tmp_path / "runner_state.json"
    source.write_bytes(b"state")
    archive = tmp_path / "runner-files.zip"
    reference = __import__("asyncio").run(
        backup_runner_files((("server_state", source),), archive)
    )
    archive.write_bytes(archive.read_bytes() + b"corrupt")
    target = tmp_path / "restored"
    target.mkdir()
    with pytest.raises(ValueError, match="backup reference"):
        __import__("asyncio").run(restore_runner_files(archive, reference, target))
    assert not list(target.rglob("*"))


def test_runner_backup_cli_exposes_explicit_archive_and_restore_commands(tmp_path):
    observed = subprocess.run(
        [sys.executable, "-m", "src.cli.framework_runner_backup", "dump", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=30,
    )
    assert observed.returncode == 0, (observed.stdout, observed.stderr)
    assert all(value in observed.stdout for value in (b"--state", b"--journal", b"--archive", b"--reference"))


@pytest.mark.asyncio
async def test_runner_backup_cli_dumps_and_restores_files(tmp_path):
    from src.cli import framework_runner_backup as cli

    state = tmp_path / "runner_state.json"
    journal = tmp_path / "runner.sqlite3"
    state.write_bytes(b"state")
    journal.write_bytes(b"journal")
    archive = tmp_path / "runner.zip"
    reference = tmp_path / "runner.reference.json"
    result = await cli.execute(
        SimpleNamespace(
            command="dump",
            state=[state],
            journal=[journal],
            archive=archive,
            reference=reference,
            destination_root=None,
        )
    )
    assert result["file_count"] == 2
    restored = tmp_path / "restored"
    restored.mkdir()
    state.unlink()
    journal.unlink()
    result = await cli.execute(
        SimpleNamespace(
            command="restore",
            state=None,
            journal=None,
            archive=archive,
            reference=reference,
            destination_root=restored,
        )
    )
    assert result == {"created": 2, "existing": 0}
    assert (restored / "server_state" / state.name).read_bytes() == b"state"
    assert (restored / "runner_journal" / journal.name).read_bytes() == b"journal"
