"""Read-only release and backup gates for a deployment handoff."""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.runtime.framework_backup_manifest import summarize_backup_manifest, verify_backup_manifest_with_digest
from src.runtime.framework_backup_retention_audit import summarize_backup_retention
from src.runtime.framework_release_archive import require_installed_release
from src.schemas.framework_release import FrameworkReleaseReference


LOGGER = logging.getLogger(__name__)


class FrameworkDeploymentPreflightReport(BaseModel):
    """Verified identities required before a deployment handoff."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    release_source_revision: str = Field(min_length=1)
    release_archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    backup_manifest_id: str = Field(min_length=1)
    backup_manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    quiescence_status: Literal["attested"] = "attested"


def run_deployment_preflight(
    project: Path,
    release_store: Path,
    release_reference,
    backup_manifest: Path,
    *,
    require_retention_complete: bool = False,
) -> FrameworkDeploymentPreflightReport:
    """Verify installed release bytes and a quiesced backup before startup.

    This function is intentionally read-only. It does not start workers,
    connect to services, mutate queues, restore archives or choose retention.
    """

    try:
        reference = FrameworkReleaseReference.model_validate(release_reference)
        release = require_installed_release(Path(project), Path(release_store), reference)
        manifest, digest = verify_backup_manifest_with_digest(backup_manifest)
        backup = summarize_backup_manifest(manifest, digest, require_quiescence=True)
        if require_retention_complete:
            retention = summarize_backup_retention(manifest, digest)
            if retention.status != "complete":
                issues = ",".join(retention.issues) or "unknown_issue"
                raise ValueError(f"Backup retention audit is incomplete: {issues}")
        report = FrameworkDeploymentPreflightReport(
            release_source_revision=release.source_revision,
            release_archive_sha256=reference.archive_sha256,
            backup_manifest_id=backup.manifest_id,
            backup_manifest_sha256=backup.manifest_sha256,
        )
        LOGGER.info("framework_deployment_preflight_verified", extra={
            "framework_release_revision": report.release_source_revision,
            "framework_release_sha256": report.release_archive_sha256,
            "backup_manifest_id": report.backup_manifest_id,
            "backup_manifest_sha256": report.backup_manifest_sha256,
        })
        return report
    except Exception as exc:
        LOGGER.error("framework_deployment_preflight_failed", extra={"error_type": type(exc).__name__})
        raise
