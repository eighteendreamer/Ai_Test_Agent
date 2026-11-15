from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


def _closure_file(tmp_path: Path) -> Path:
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    closure = FrameworkBackupClosure(
        binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint",
        checkpoint_ids=("checkpoint",), delta_checkpoint_ids=("checkpoint",),
        application_identities={"session": ("session",), "task": ("task",), "attempt": ("attempt",)},
    )
    path = tmp_path / "closure.json"
    path.write_text(closure.model_dump_json(indent=2), encoding="utf-8")
    return path


def _reference_files(tmp_path: Path) -> dict[str, Path]:
    from src.runtime.framework_mysql_backup import MySQLBackupReference
    from src.runtime.framework_postgres_backup import PostgresBackupReference
    from src.runtime.framework_redis_backup import RedisBackupReference

    values = {
        "postgres": PostgresBackupReference(archive_sha256="1" * 64, size_bytes=10,
            source_database="qa", server_version="PostgreSQL 18", snapshot_id="snapshot"),
        "mysql": MySQLBackupReference(archive_sha256="2" * 64, size_bytes=11,
            source_database="qa", server_version="MySQL 8.0", tables=("model_config",)),
        "redis": RedisBackupReference(archive_sha256="3" * 64, size_bytes=12, key_count=1),
    }
    paths = {}
    for key, value in values.items():
        path = tmp_path / f"{key}.reference.json"
        path.write_text(value.model_dump_json(indent=2), encoding="utf-8")
        paths[key] = path
    return paths


def test_manifest_cli_help_exposes_all_reference_inputs(tmp_path):
    result = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_manifest", "--help"],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    (tmp_path / "manifest-cli-help.stdout").write_bytes(result.stdout)
    (tmp_path / "manifest-cli-help.stderr").write_bytes(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert all(value in result.stdout for value in (
        b"--postgres-reference", b"--mysql-reference", b"--redis-reference", b"--closure", b"--output",
        b"--runner-reference", b"--local-file-reference", b"--quiescence-evidence",
    ))


@pytest.mark.asyncio
async def test_manifest_cli_publishes_bound_reference_json(tmp_path):
    import src.cli.framework_backup_manifest as cli

    closure_path = _closure_file(tmp_path)
    refs = _reference_files(tmp_path)
    output = tmp_path / "manifest.json"
    args = SimpleNamespace(
        manifest_id="backup-1", captured_at="2026-11-15T00:00:00+00:00", closure=closure_path,
        postgres_reference=refs["postgres"], mysql_reference=refs["mysql"], redis_reference=refs["redis"],
        object_reference=None, closure_file="captured/closure.json", postgres_file="pg.custom.dump",
        mysql_file="mysql.custom.sql", redis_file="redis.custom.zip", object_archive_file=None, output=output,
    )

    result = await cli.execute(args)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result["manifest_id"] == "backup-1"
    assert result["manifest_sha256"] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert payload["closure_file"] == "captured/closure.json"
    assert payload["postgres_file"] == "pg.custom.dump"
    assert payload["mysql_file"] == "mysql.custom.sql"
    assert payload["redis_file"] == "redis.custom.zip"
    assert payload["object_archive"] is None

    with pytest.raises(FileExistsError):
        await cli.execute(args)


@pytest.mark.asyncio
async def test_manifest_cli_publishes_v3_quiescence_evidence(tmp_path):
    import src.cli.framework_backup_manifest as cli
    from src.runtime.framework_backup_manifest import FrameworkBackupQuiescenceEvidence

    closure_path = _closure_file(tmp_path)
    refs = _reference_files(tmp_path)
    evidence_path = tmp_path / "quiescence.json"
    evidence_path.write_text(FrameworkBackupQuiescenceEvidence(
        evidence_id="probe-cli", observed_at=datetime.now(timezone.utc),
        components=("postgres", "mysql", "redis"), method="operator_attestation",
    ).model_dump_json(indent=2), encoding="utf-8")
    output = tmp_path / "manifest-v3.json"
    args = SimpleNamespace(
        manifest_id="backup-v3", captured_at="2026-11-15T00:00:00+00:00", closure=closure_path,
        postgres_reference=refs["postgres"], mysql_reference=refs["mysql"], redis_reference=refs["redis"],
        object_reference=None, closure_file="closure.json", postgres_file="postgres.dump",
        mysql_file="mysql.sql", redis_file="redis.zip", object_archive_file=None, output=output,
        quiescence_evidence=evidence_path,
    )

    result = await cli.execute(args)
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert result["manifest_id"] == "backup-v3" and payload["schema_version"] == 3
    assert payload["quiescence_evidence_file"] == evidence_path.name
