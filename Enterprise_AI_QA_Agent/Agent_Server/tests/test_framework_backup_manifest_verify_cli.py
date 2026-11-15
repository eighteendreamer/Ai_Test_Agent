from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest


def _write_manifest_set(tmp_path: Path) -> Path:
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure
    from src.runtime.framework_mysql_backup import MySQLBackupReference
    from src.runtime.framework_postgres_backup import PostgresBackupReference
    from src.runtime.framework_redis_backup import RedisBackupReference

    closure = FrameworkBackupClosure(
        binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint",
        checkpoint_ids=("checkpoint",), delta_checkpoint_ids=("checkpoint",),
        application_identities={"session": ("session",), "task": ("task",), "attempt": ("attempt",)},
    )
    closure_bytes = closure.model_dump_json(indent=2).encode("utf-8")
    archives = {"postgres.dump": b"pg", "mysql.sql": b"mysql", "redis.zip": b"redis"}
    for name, content in archives.items():
        (tmp_path / name).write_bytes(content)
    refs = {
        "postgres": PostgresBackupReference(archive_sha256=hashlib.sha256(archives["postgres.dump"]).hexdigest(),
            size_bytes=2, source_database="qa", server_version="PostgreSQL 18", snapshot_id="snapshot"),
        "mysql": MySQLBackupReference(archive_sha256=hashlib.sha256(archives["mysql.sql"]).hexdigest(),
            size_bytes=5, source_database="qa", server_version="MySQL 8", tables=("model_config",)),
        "redis": RedisBackupReference(archive_sha256=hashlib.sha256(archives["redis.zip"]).hexdigest(),
            size_bytes=5, key_count=1),
    }
    manifest = FrameworkBackupManifest(
        manifest_id="verify-cli", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
    )
    (tmp_path / "closure.json").write_bytes(closure_bytes)
    path = tmp_path / "manifest.json"
    write_backup_manifest(path, manifest)
    return path


def test_verify_cli_help_is_available(tmp_path):
    result = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_manifest_verify", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    (tmp_path / "verify-help.stdout").write_bytes(result.stdout)
    (tmp_path / "verify-help.stderr").write_bytes(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert b"--manifest" in result.stdout and b"--require-quiescence" in result.stdout


def test_verify_cli_reports_success_and_rejects_archive_drift(tmp_path):
    manifest = _write_manifest_set(tmp_path)
    result = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_manifest_verify",
        "--manifest", str(manifest)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, timeout=30)
    assert result.returncode == 0, (result.stdout, result.stderr)
    payload = json.loads(result.stdout)
    assert payload["verified"] is True
    assert payload["quiescence_status"] == "unverified"
    required = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_manifest_verify",
        "--manifest", str(manifest), "--require-quiescence"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    assert required.returncode == 1
    assert b"framework_backup_manifest_verify_failed" in required.stderr

    (tmp_path / "mysql.sql").write_bytes(b"tampered")
    failed = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_manifest_verify",
        "--manifest", str(manifest)], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, timeout=30)
    assert failed.returncode == 1
    assert b"framework_backup_manifest_verify_failed" in failed.stderr
    assert b"tampered" not in failed.stderr
