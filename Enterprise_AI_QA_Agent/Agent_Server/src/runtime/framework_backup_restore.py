"""Restore a verified multi-store manifest through the existing native restore ports.

This is an operator maintenance path, not a distributed transaction.  The
manifest and every local archive are verified before the first target write;
each native restore retains its own empty-target and no-overwrite contract.
"""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Sequence

from src.runtime.framework_backup_manifest import verify_backup_manifest_with_digest
from src.runtime.framework_backup_retention_audit import summarize_backup_retention
from src.runtime.framework_mysql_backup import restore_mysql_tables, validate_mysql_restore_target
from src.runtime.framework_object_backup import restore_framework_objects, validate_framework_object_restore_target
from src.runtime.framework_runner_backup import restore_runner_files, validate_runner_restore_target
from src.runtime.framework_local_file_backup import restore_local_files, validate_local_file_restore_target
from src.runtime.framework_postgres_backup import restore_postgres_database, validate_postgres_restore_target
from src.runtime.framework_redis_backup import restore_redis_keys, validate_redis_restore_target


LOGGER = logging.getLogger(__name__)


class BackupManifestRestoreError(RuntimeError):
    """A native restore failed after the manifest verification gate."""

    def __init__(self, stage: str, cause: BaseException):
        self.stage = stage
        self.cause = cause
        super().__init__(f"Backup manifest restore failed at {stage} ({type(cause).__name__})")


def _archive(root: Path, filename: str, label: str) -> Path:
    candidate = (root / filename).resolve()
    if root not in candidate.parents or not candidate.is_file():
        raise ValueError(f"{label} archive is missing or outside the manifest directory")
    return candidate


async def restore_backup_manifest(
    settings: Any,
    manifest_path: Path,
    *,
    redis_client: Any,
    mysql_client_options: str,
    object_storage: Any | None = None,
    postgres_restore_command: Sequence[str] = ("pg_restore",),
    mysql_restore_command: Sequence[str] = ("mysql",),
    runner_destination_root: Path | None = None,
    runner_artifact_destinations=None,
    local_file_destination_root: Path | None = None,
    local_artifact_destinations=None,
    require_quiescence: bool = False,
    require_retention_complete: bool = False,
    timeout: int = 120,
) -> dict[str, Any]:
    """Restore all stores declared by one verified manifest.

    PostgreSQL and MySQL restore functions run in worker threads because their
    native clients are synchronous.  A failure is surfaced with its stage and
    is never converted into a successful partial result.
    """
    if redis_client is None:
        raise ValueError("Redis client is required for manifest restore")
    if not isinstance(mysql_client_options, str) or not mysql_client_options.strip():
        raise ValueError("MySQL private option file is required for manifest restore")

    path = Path(manifest_path)
    manifest, digest = verify_backup_manifest_with_digest(path)
    if require_quiescence and manifest.schema_version != 3:
        raise ValueError("Manifest lacks schema v3 producer quiescence evidence")
    if require_retention_complete:
        retention = summarize_backup_retention(manifest, digest)
        if retention.status != "complete":
            issues = ",".join(retention.issues) or "unknown_issue"
            raise ValueError(f"Backup retention audit is incomplete: {issues}")
    if manifest.object_archive is not None and object_storage is None:
        raise ValueError("Manifest contains external objects but no object storage was provided")
    if manifest.runner_archive is not None and runner_destination_root is None:
        raise ValueError("Manifest contains Runner files but no destination root was provided")
    if manifest.local_file_archive is not None and local_file_destination_root is None:
        raise ValueError("Manifest contains local files but no destination root was provided")

    root = path.resolve().parent
    archives = {
        "postgres": _archive(root, manifest.postgres_file, "PostgreSQL"),
        "mysql": _archive(root, manifest.mysql_file, "MySQL"),
        "redis": _archive(root, manifest.redis_file, "Redis"),
    }
    if manifest.object_archive is not None:
        archives["objects"] = _archive(root, manifest.object_archive_file, "Object")
    if manifest.runner_archive is not None:
        archives["runner"] = _archive(root, manifest.runner_archive_file, "Runner")
    if manifest.local_file_archive is not None:
        archives["local_files"] = _archive(root, manifest.local_file_archive_file, "Local file")
    local_originals = (
        manifest.database_inventory.local_file_references if manifest.database_inventory is not None else None
    )
    runner_originals = (
        tuple(item for item in manifest.database_inventory.runner_artifact_references if item.status == "present")
        if manifest.database_inventory is not None else ()
    )

    stages: dict[str, Any] = {}
    stage = "preflight.postgres"
    try:
        await asyncio.to_thread(validate_postgres_restore_target, settings)
        stage = "preflight.mysql"
        await asyncio.to_thread(validate_mysql_restore_target, settings)
        stage = "preflight.redis"
        await validate_redis_restore_target(redis_client, archives["redis"], manifest.redis)
        if manifest.object_archive is not None:
            stage = "preflight.objects"
            await validate_framework_object_restore_target(
                object_storage,
                archives["objects"],
                manifest.object_archive,
            )
        if manifest.runner_archive is not None:
            stage = "preflight.runner"
            await validate_runner_restore_target(
                archives["runner"], manifest.runner_archive, runner_destination_root,
                artifact_references=runner_originals,
                artifact_destinations=runner_artifact_destinations,
            )
        if manifest.local_file_archive is not None:
            stage = "preflight.local_files"
            await validate_local_file_restore_target(
                archives["local_files"], manifest.local_file_archive, local_file_destination_root,
                originals=local_originals,
                artifact_destinations=local_artifact_destinations,
            )

        stage = "postgres"
        await asyncio.to_thread(
            restore_postgres_database,
            settings,
            archives["postgres"],
            manifest.postgres,
            restore_command=tuple(postgres_restore_command),
            timeout=timeout,
        )
        stages[stage] = {"restored": True, "archive_sha256": manifest.postgres.archive_sha256}

        stage = "mysql"
        await asyncio.to_thread(
            restore_mysql_tables,
            settings,
            archives["mysql"],
            manifest.mysql,
            client_options=mysql_client_options,
            restore_command=tuple(mysql_restore_command),
            timeout=timeout,
        )
        stages[stage] = {"restored": True, "archive_sha256": manifest.mysql.archive_sha256}

        stage = "redis"
        stages[stage] = await restore_redis_keys(
            redis_client,
            archives["redis"],
            manifest.redis,
        )

        if manifest.object_archive is not None:
            stage = "objects"
            stages[stage] = await restore_framework_objects(
                object_storage,
                archives["objects"],
                manifest.object_archive,
            )
        if manifest.runner_archive is not None:
            stage = "runner"
            stages[stage] = await restore_runner_files(
                archives["runner"], manifest.runner_archive, runner_destination_root,
                artifact_references=runner_originals,
                artifact_destinations=runner_artifact_destinations,
            )
        if manifest.local_file_archive is not None:
            stage = "local_files"
            stages[stage] = await restore_local_files(
                archives["local_files"], manifest.local_file_archive, local_file_destination_root,
                originals=local_originals,
                artifact_destinations=local_artifact_destinations,
            )
    except Exception as exc:
        LOGGER.error("framework_backup_manifest_restore_failed", extra={
            "manifest_id": manifest.manifest_id,
            "stage": stage,
            "recovery_phase": stage,
            "error_type": type(exc).__name__,
            "completed_stage_count": len(stages),
        })
        raise BackupManifestRestoreError(stage, exc) from exc

    LOGGER.info("framework_backup_manifest_restored", extra={
        "manifest_id": manifest.manifest_id,
        "stage_count": len(stages),
    })
    return {"manifest_id": manifest.manifest_id, "stages": stages}
