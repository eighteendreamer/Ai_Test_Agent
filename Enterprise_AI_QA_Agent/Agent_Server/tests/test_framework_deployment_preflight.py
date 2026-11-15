from __future__ import annotations

from pathlib import Path
import subprocess
import sys

import pytest

from tests.test_framework_backup_manifest import _write_minimal_manifest_for_audit


ROOT = Path(__file__).resolve().parents[2]


def test_deployment_preflight_binds_installed_release_to_quiesced_manifest(tmp_path):
    from src.runtime.framework_deployment_preflight import run_deployment_preflight
    from src.runtime.framework_backup_manifest import FrameworkBackupQuiescenceEvidence
    from src.runtime.framework_release_archive import archive_release, restore_release
    from datetime import datetime, timezone

    store = tmp_path / "release-store"
    reference = archive_release(ROOT, store)
    project = tmp_path / "installed"
    restore_release(store, reference, project)
    manifest_dir = tmp_path / "manifest"
    manifest_dir.mkdir()
    manifest = _write_minimal_manifest_for_audit(manifest_dir, schema_version=3, evidence=(
        FrameworkBackupQuiescenceEvidence(
            evidence_id="deployment-probe", observed_at=datetime.now(timezone.utc),
            components=("postgres", "mysql", "redis"), method="deployment_probe",
        )
    ))

    report = run_deployment_preflight(project, store, reference, manifest)

    assert report.release_archive_sha256 == reference.archive_sha256
    assert report.backup_manifest_id == "audit-manifest"
    assert report.quiescence_status == "attested"


def test_deployment_preflight_rejects_legacy_manifest_before_startup(tmp_path):
    from src.runtime.framework_deployment_preflight import run_deployment_preflight
    from src.runtime.framework_release_archive import archive_release, restore_release
    from datetime import datetime, timezone

    store = tmp_path / "release-store"
    reference = archive_release(ROOT, store)
    project = tmp_path / "installed"
    restore_release(store, reference, project)
    manifest_dir = tmp_path / "manifest"
    manifest_dir.mkdir()
    manifest = _write_minimal_manifest_for_audit(manifest_dir)

    with pytest.raises(ValueError, match="quiescence"):
        run_deployment_preflight(project, store, reference, manifest)


def test_deployment_preflight_cli_is_read_only_and_explicit(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupQuiescenceEvidence
    from src.runtime.framework_release_archive import archive_release, restore_release
    from datetime import datetime, timezone

    store = tmp_path / "release-store"
    reference = archive_release(ROOT, store)
    project = tmp_path / "installed"
    restore_release(store, reference, project)
    reference_path = tmp_path / "release-reference.json"
    reference_path.write_text(reference.model_dump_json(indent=2), encoding="utf-8")
    manifest_dir = tmp_path / "manifest"
    manifest_dir.mkdir()
    manifest = _write_minimal_manifest_for_audit(manifest_dir, schema_version=3, evidence=(
        FrameworkBackupQuiescenceEvidence(
            evidence_id="deployment-cli", observed_at=datetime.now(timezone.utc),
            components=("postgres", "mysql", "redis"), method="operator_attestation",
        )
    ))
    result = subprocess.run([
        sys.executable, "-m", "src.cli.framework_deployment_preflight",
        "--project", str(project), "--release-store", str(store),
        "--release-reference", str(reference_path), "--backup-manifest", str(manifest),
    ], cwd=ROOT / "Agent_Server", capture_output=True, timeout=120)

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert b'"quiescence_status": "attested"' in result.stdout
