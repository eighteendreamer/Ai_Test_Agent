from __future__ import annotations

from pathlib import Path
import hashlib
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


def test_deployment_preflight_requires_complete_retention_when_explicit(tmp_path):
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
            evidence_id="deployment-retention", observed_at=datetime.now(timezone.utc),
            components=("postgres", "mysql", "redis"), method="deployment_probe",
        )
    ))

    with pytest.raises(ValueError, match="retention"):
        run_deployment_preflight(project, store, reference, manifest, require_retention_complete=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_after_read", [False, True])
async def test_deployment_preflight_accepts_complete_retention_when_explicit(
    tmp_path, monkeypatch, replace_after_read,
):
    from datetime import datetime, timezone
    from tests.test_framework_database_manifest import manifest_files
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, FrameworkBackupQuiescenceEvidence, write_backup_manifest,
    )
    from src.runtime.framework_database_backup_inventory import write_database_backup_inventory
    from src.runtime.framework_release_archive import archive_release, restore_release
    from src.runtime.framework_deployment_preflight import run_deployment_preflight

    manifest_dir = tmp_path / "manifest"
    manifest_dir.mkdir()
    manifest_path, original = await manifest_files(manifest_dir)
    facts = original.database_inventory.model_copy(update={
        "resource_cleanup_activity_captured": True,
        "resource_cleanup_query_activity_captured": True,
        "resource_allocation_activity_captured": True,
        "runner_reconciliation_captured": True,
    })
    inventory_path = manifest_dir / "retention-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    evidence_path = manifest_dir / "quiescence.json"
    evidence = FrameworkBackupQuiescenceEvidence(
        evidence_id="deployment-retention-complete", observed_at=datetime.now(timezone.utc),
        components=("postgres", "mysql", "redis", "object_storage"), method="deployment_probe",
    )
    evidence_path.write_text(evidence.model_dump_json(indent=2), encoding="utf-8")
    payload = original.model_dump(mode="json")
    payload.update(
        schema_version=3,
        database_inventory=facts.model_dump(mode="json"),
        database_inventory_file=inventory_path.name,
        database_inventory_sha256=inventory_sha,
        quiescence_evidence_file=evidence_path.name,
        quiescence_evidence_sha256=hashlib.sha256(evidence_path.read_bytes()).hexdigest(),
    )
    complete_manifest_path = manifest_dir / "complete-manifest.json"
    write_backup_manifest(complete_manifest_path, FrameworkBackupManifest.model_validate(payload))

    store = tmp_path / "release-store"
    reference = archive_release(ROOT, store)
    project = tmp_path / "installed"
    restore_release(store, reference, project)

    original_bytes = complete_manifest_path.read_bytes()
    if replace_after_read:
        read_bytes = Path.read_bytes
        closure_path = manifest_dir / original.closure_file

        def replace_during_archive_check(path):
            if path == closure_path:
                complete_manifest_path.write_bytes(b"{}")
            return read_bytes(path)

        monkeypatch.setattr(Path, "read_bytes", replace_during_archive_check)

    report = run_deployment_preflight(project, store, reference, complete_manifest_path, require_retention_complete=True)

    assert report.quiescence_status == "attested"
    assert report.backup_manifest_sha256 == hashlib.sha256(original_bytes).hexdigest()
    if replace_after_read:
        assert complete_manifest_path.read_bytes() == b"{}"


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
    gated = subprocess.run([
        sys.executable, "-m", "src.cli.framework_deployment_preflight",
        "--project", str(project), "--release-store", str(store),
        "--release-reference", str(reference_path), "--backup-manifest", str(manifest),
        "--require-retention-complete",
    ], cwd=ROOT / "Agent_Server", capture_output=True, timeout=120)
    assert gated.returncode != 0
    assert b"error_type=ValueError" in gated.stderr
    help_result = subprocess.run([
        sys.executable, "-m", "src.cli.framework_deployment_preflight", "--help",
    ], cwd=ROOT / "Agent_Server", capture_output=True, timeout=30)
    assert help_result.returncode == 0
    assert b"--require-retention-complete" in help_result.stdout
