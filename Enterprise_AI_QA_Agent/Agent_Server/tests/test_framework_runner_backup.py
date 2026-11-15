from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from time import monotonic
import zipfile
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("via_cli", [False, True], ids=["library", "independent-cli"])
async def test_runner_backup_preserves_committed_wal_and_excludes_uncommitted_writes(tmp_path, monkeypatch, via_cli):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.application.compatibility import runner_client
    from src.runtime.framework_runner_backup import (
        RunnerBackupReference, backup_runner_files, restore_runner_files,
    )

    journal_path = tmp_path / "runner # evidence.sqlite3"
    journal = RunnerJournal(journal_path, base_url="http://test", runner_id="runner-wal")
    try:
        assert journal._db.execute("PRAGMA journal_mode=WAL").fetchone()[0] == "wal"
        journal._db.execute("PRAGMA wal_autocheckpoint=0")
        journal._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        journal.enqueue([
            {"task_id": "unknown-task", "metadata": {"assignment_id": "unknown-assignment"}},
            {"task_id": "report-task", "metadata": {"assignment_id": "report-assignment"}},
        ])
        journal.update("unknown-assignment", "executing")
        journal.begin_external_execution(journal.entries()[0]["task"])
        journal.update("report-assignment", "report_ready", payload={"status": "passed", "result": {"value": 7}})
        journal.begin_poll(limit=2, sequence=1, epoch="poll-epoch")
        expected_entries = journal.entries()
        expected_poll = journal.pending_poll()

        # Reproduce the actual gap: main-file-only copying omits all these
        # committed records while the WAL writer remains open and quiescent.
        raw_copy = tmp_path / "main-only.sqlite3"
        raw_copy.write_bytes(journal_path.read_bytes())
        with sqlite3.connect(raw_copy) as copied:
            assert copied.execute("SELECT COUNT(*) FROM entries").fetchone()[0] == 0
        observed_files = (journal_path, Path(str(journal_path) + "-wal"), Path(str(journal_path) + ".lock"))
        before = {path: path.read_bytes() for path in observed_files}
        journal._db.execute("BEGIN IMMEDIATE")
        journal._db.execute("UPDATE entries SET reason='not-committed'")

        archive = tmp_path / "runner.zip"
        if via_cli:
            reference_path = tmp_path / "runner.reference.json"
            observed = await asyncio.to_thread(subprocess.run, [
                sys.executable, "-m", "src.cli.framework_runner_backup", "dump", "--journal", str(journal_path),
                "--archive", str(archive), "--reference", str(reference_path),
            ], cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
            (tmp_path / "dump.stdout").write_bytes(observed.stdout)
            (tmp_path / "dump.stderr").write_bytes(observed.stderr)
            assert observed.returncode == 0, (observed.stdout, observed.stderr)
            reference = RunnerBackupReference.model_validate_json(reference_path.read_bytes())
        else:
            reference = await backup_runner_files((("runner_journal", journal_path),), archive)

        assert {path: path.read_bytes() for path in observed_files} == before
        target = tmp_path / "restored"
        target.mkdir()
        assert await restore_runner_files(archive, reference, target) == {"created": 1, "existing": 0}
        assert await restore_runner_files(archive, reference, target) == {"created": 0, "existing": 1}
        restored = RunnerJournal(target / "runner_journal" / journal_path.name,
            base_url="http://test", runner_id="runner-wal")
        try:
            assert restored.entries() == expected_entries
            assert restored.pending_poll() == expected_poll
            assert restored._db.execute("PRAGMA integrity_check").fetchall()[0][0] == "ok"
        finally:
            restored.close()

        reports = []
        class RecoveryClient(runner_client.CompatibilityRunnerClient):
            def heartbeat(self, status="online"):
                pass

            def execute_task(self, task):
                pytest.fail("Restored unknown execution must not be replayed")

            def report(self, task_id, payload):
                reports.append((task_id, payload))

        def forbidden_request(*args, **kwargs):
            pytest.fail("Controlled recovery must not access a remote target")

        monkeypatch.setattr(runner_client, "_json_request", forbidden_request)
        client = RecoveryClient(base_url="http://test", runner_id="runner-wal", name="Restored Runner",
            capabilities=[], devices=[], max_parallel=1, poll_interval=1, executor="dry-run",
            state_file=target / "runner_journal" / journal_path.name)
        try:
            assert client.run_once() == 1
            assert reports == [("report-task", expected_entries[1]["payload"])]
            unknown, = client.journal.entries()
            assert unknown["phase"] == "review" and unknown["reason"] == "unknown_executing"
            assert unknown["payload"] == expected_entries[0]["payload"]
            assert client.journal.pending_poll() == expected_poll
        finally:
            client.close()
        assert journal._db.in_transaction
        assert not list(tmp_path.glob(".framework-runner-*"))
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_runner_backup_rejects_corrupt_sqlite_without_publishing(tmp_path):
    from src.runtime.framework_runner_backup import backup_runner_files

    journal_path = tmp_path / "corrupt.sqlite3"
    journal_path.write_bytes(b"SQLite format 3\x00not-a-database")
    archive = tmp_path / "runner.zip"
    with pytest.raises(sqlite3.DatabaseError):
        await backup_runner_files((("runner_journal", journal_path),), archive)
    assert journal_path.read_bytes() == b"SQLite format 3\x00not-a-database"
    assert not archive.exists() and not list(tmp_path.glob(".framework-runner-*"))


@pytest.mark.asyncio
async def test_runner_backup_bounds_exclusive_sqlite_lock_and_cleans_staging(tmp_path):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.runtime.framework_runner_backup import backup_runner_files

    path = tmp_path / "locked.sqlite3"
    journal = RunnerJournal(path, base_url="http://test", runner_id="runner")
    try:
        journal._db.execute("BEGIN EXCLUSIVE")
        destination = tmp_path / "runner.zip"
        started = monotonic()
        with pytest.raises((TimeoutError, sqlite3.OperationalError)):
            await asyncio.wait_for(backup_runner_files((("runner_journal", path),), destination,
                timeout=.1), timeout=5)
        assert monotonic() - started < 2, "The outer watchdog must not stand in for the SQLite deadline"
        assert not destination.exists() and not list(tmp_path.glob(".framework-runner-*"))
        assert journal._db.in_transaction
    finally:
        journal.close()


@pytest.mark.asyncio
async def test_runner_json_and_sqlite_files_round_trip_without_overwrite(tmp_path):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.runtime.framework_runner_backup import (
        backup_runner_files,
        restore_runner_files,
    )

    state = tmp_path / "runner_state.json"
    journal = tmp_path / "runner.sqlite3"
    state.write_text(json.dumps({"task": "private-state"}), encoding="utf-8")
    original = RunnerJournal(journal, base_url="http://test", runner_id="runner")
    original.enqueue([{"task_id": "task", "metadata": {"assignment_id": "assignment"}}])
    entries = original.entries()
    original.close()
    original_bytes = journal.read_bytes()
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
    with sqlite3.connect(target / "runner_journal" / journal.name) as database:
        assert database.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert json.loads(database.execute("SELECT task FROM entries").fetchone()[0]) == entries[0]["task"]
    assert journal.read_bytes() == original_bytes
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
    from src.application.compatibility.runner_journal import RunnerJournal

    state = tmp_path / "runner_state.json"
    journal = tmp_path / "runner.sqlite3"
    state.write_bytes(b"state")
    original = RunnerJournal(journal, base_url="http://test", runner_id="runner")
    original.enqueue([{"task_id": "task", "metadata": {"assignment_id": "assignment"}}])
    entries = original.entries()
    original.close()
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
    recovered = RunnerJournal(restored / "runner_journal" / journal.name, base_url="http://test", runner_id="runner")
    try:
        assert recovered.entries() == entries
    finally:
        recovered.close()


@pytest.mark.asyncio
async def test_runner_backup_restores_present_local_artifact_to_frozen_path(tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import backup_runner_files, restore_runner_files

    state = tmp_path / "runner_state.json"
    source = tmp_path / "artifacts" / "runner-evidence.log"
    source.parent.mkdir()
    content = b"runner local evidence"
    source.write_bytes(content)
    state.write_text(json.dumps({"schema_version": 1, "artifacts": [{
        "artifact_id": "runner-local", "local_path": str(source),
    }]}), encoding="utf-8")
    reference = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-local", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    archive = tmp_path / "runner-with-artifact.zip"
    backup = await backup_runner_files((("server_state", state),), archive,
        artifact_references=(reference,))
    source.unlink()
    assert await restore_runner_files(archive, backup, tmp_path, artifact_references=(reference,)) == {
        "created": 2, "existing": 0,
    }
    assert source.read_bytes() == content


@pytest.mark.asyncio
async def test_runner_backup_cli_round_trips_present_local_artifact_inventory(tmp_path):
    from src.cli import framework_runner_backup as cli
    from src.runtime.framework_database_backup_inventory import (
        FrameworkDatabaseBackupInventory, FrameworkRunnerArtifactReference,
    )

    state = tmp_path / "runner_state.json"
    source = tmp_path / "artifacts" / "runner-evidence.log"
    source.parent.mkdir()
    content = b"runner cli local evidence"
    source.write_bytes(content)
    state.write_text("{}", encoding="utf-8")
    artifact = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-local", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    inventory = FrameworkDatabaseBackupInventory(source_database="qa", checkpoint_schema="checkpoints",
        observed_at=datetime.now(timezone.utc), database_snapshot="1:1:", source_tables={}, table_presence={},
        session_ids=(), runtime_bindings=(), artifact_sessions={}, checkpoint_scopes=(),
        model_evidence_objects=(), tool_artifact_references=(), runner_artifact_references=(artifact,))
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(inventory.model_dump_json(), encoding="utf-8")
    archive, reference = tmp_path / "runner.zip", tmp_path / "runner.reference.json"
    result = await cli.execute(SimpleNamespace(command="dump", state=[state], journal=[], archive=archive,
        reference=reference, artifact_inventory=inventory_path))
    assert result["file_count"] == 2
    source.unlink()
    result = await cli.execute(SimpleNamespace(command="restore", archive=archive, reference=reference,
        destination_root=tmp_path, artifact_inventory=inventory_path))
    assert result == {"created": 2, "existing": 0}
    assert source.read_bytes() == content


@pytest.mark.asyncio
async def test_restored_runner_artifact_is_readable_through_runner_service(tmp_path):
    from types import SimpleNamespace
    from src.application.compatibility.runner_service import CompatibilityRunnerService
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.schemas.compatibility_runner import CompatibilityArtifactRecord
    from src.runtime.framework_runner_backup import backup_runner_files, restore_runner_files

    artifact_root = tmp_path / "artifacts"
    source = artifact_root / "runner-evidence.log"
    source.parent.mkdir(parents=True)
    content = b"runner service evidence"
    source.write_bytes(content)
    settings = SimpleNamespace(storage=SimpleNamespace(artifact_root_dir=str(artifact_root)),
        data_dir=str(tmp_path / "data"))
    service = CompatibilityRunnerService(settings=settings)
    artifact_id = "runner-service-local"
    service._artifacts[artifact_id] = CompatibilityArtifactRecord(
        artifact_id=artifact_id, task_id="task", dispatch_id="dispatch", plan_id="plan",
        runner_id="runner", environment_id="env", type="runner_log", uri="/api/v1/compatibility/artifacts/runner-service-local/content",
        label=source.name, created_at="2026-11-15T00:00:00Z", metadata={"local_path": str(source)})
    assert (await service.read_artifact_content(artifact_id))["path"] == source.resolve()
    state = tmp_path / "runner_state.json"
    state.write_text("{}", encoding="utf-8")
    frozen = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id=artifact_id, uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    archive = tmp_path / "runner-service.zip"
    reference = await backup_runner_files((("server_state", state),), archive,
        artifact_references=(frozen,))
    source.unlink()
    await restore_runner_files(archive, reference, tmp_path, artifact_references=(frozen,))
    assert (await service.read_artifact_content(artifact_id))["path"] == source.resolve()


@pytest.mark.asyncio
async def test_runner_backup_restores_artifact_to_explicit_cross_host_destination(tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import backup_runner_files, restore_runner_files

    source_root = tmp_path / "source-host"
    target_root = tmp_path / "target-host"
    source = source_root / "artifacts" / "runner-evidence.log"
    target = target_root / "runner-data" / source.name
    source.parent.mkdir(parents=True)
    target_root.mkdir()
    content = b"cross-host runner evidence"
    source.write_bytes(content)
    state = source_root / "runner_state.json"
    state.write_text("{}", encoding="utf-8")
    artifact = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-cross-host", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    archive = tmp_path / "runner-cross-host.zip"
    reference = await backup_runner_files((("server_state", state),), archive,
        artifact_references=(artifact,))
    source.unlink()
    assert await restore_runner_files(archive, reference, target_root,
        artifact_references=(artifact,), artifact_destinations={artifact.artifact_id: target}) == {
        "created": 2, "existing": 0,
    }
    assert target.read_bytes() == content
    assert not (source_root / "artifacts" / source.name).exists()


@pytest.mark.asyncio
async def test_runner_backup_cli_restores_artifact_with_explicit_destination_map(tmp_path):
    from src.cli import framework_runner_backup as cli
    from src.runtime.framework_database_backup_inventory import (
        FrameworkDatabaseBackupInventory, FrameworkRunnerArtifactReference,
    )

    source_root = tmp_path / "source-host"
    target_root = tmp_path / "target-host"
    source = source_root / "artifacts" / "runner-evidence.log"
    target = target_root / "runner-data" / source.name
    source.parent.mkdir(parents=True)
    target_root.mkdir()
    content = b"cross-host runner cli evidence"
    source.write_bytes(content)
    state = source_root / "runner_state.json"
    state.write_text("{}", encoding="utf-8")
    artifact = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-cross-host-cli", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    inventory = FrameworkDatabaseBackupInventory(source_database="qa", checkpoint_schema="checkpoints",
        observed_at=datetime.now(timezone.utc), database_snapshot="1:1:", source_tables={}, table_presence={},
        session_ids=(), runtime_bindings=(), artifact_sessions={}, checkpoint_scopes=(),
        model_evidence_objects=(), tool_artifact_references=(), runner_artifact_references=(artifact,))
    inventory_path = tmp_path / "inventory.json"
    inventory_path.write_text(inventory.model_dump_json(), encoding="utf-8")
    map_path = tmp_path / "artifact-destinations.json"
    map_path.write_text(json.dumps({artifact.artifact_id: str(target)}), encoding="utf-8")
    archive, reference = tmp_path / "runner.zip", tmp_path / "runner.reference.json"
    await cli.execute(SimpleNamespace(command="dump", state=[state], journal=[], archive=archive,
        reference=reference, artifact_inventory=inventory_path))
    source.unlink()
    assert await cli.execute(SimpleNamespace(command="restore", archive=archive, reference=reference,
        destination_root=target_root, artifact_inventory=inventory_path,
        artifact_destinations=map_path)) == {"created": 2, "existing": 0}
    assert target.read_bytes() == content


@pytest.mark.asyncio
async def test_runner_backup_rejects_cross_host_destination_escape_before_writes(tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import backup_runner_files, restore_runner_files

    source = tmp_path / "source" / "runner-evidence.log"
    source.parent.mkdir()
    source.write_bytes(b"escape check")
    state = tmp_path / "source" / "runner_state.json"
    state.write_text("{}", encoding="utf-8")
    artifact = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-escape", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(source.read_bytes()).hexdigest(),
        size_bytes=source.stat().st_size)
    archive = tmp_path / "runner.zip"
    reference = await backup_runner_files((("server_state", state),), archive,
        artifact_references=(artifact,))
    source.unlink()
    target_root = tmp_path / "target"
    target_root.mkdir()
    outside = tmp_path / "outside" / source.name
    with pytest.raises(ValueError, match="escapes destination root"):
        await restore_runner_files(archive, reference, target_root,
            artifact_references=(artifact,), artifact_destinations={artifact.artifact_id: outside})
    assert not list(target_root.rglob("*"))


def test_runner_backup_cli_help_exposes_runner_artifact_inventory():
    observed = subprocess.run([sys.executable, "-m", "src.cli.framework_runner_backup", "dump", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert observed.returncode == 0
    assert b"--artifact-inventory" in observed.stdout
    restore = subprocess.run([sys.executable, "-m", "src.cli.framework_runner_backup", "restore", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert restore.returncode == 0 and b"--artifact-destinations" in restore.stdout
