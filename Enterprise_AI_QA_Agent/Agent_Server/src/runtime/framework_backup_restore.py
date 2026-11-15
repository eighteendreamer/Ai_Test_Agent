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

from src.runtime.framework_backup_manifest import verify_backup_manifest
from src.runtime.framework_mysql_backup import restore_mysql_tables, validate_mysql_restore_target
from src.runtime.framework_object_backup import restore_framework_objects, validate_framework_object_restore_target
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
    manifest = verify_backup_manifest(path)
    if manifest.object_archive is not None and object_storage is None:
        raise ValueError("Manifest contains external objects but no object storage was provided")

    root = path.resolve().parent
    archives = {
        "postgres": _archive(root, manifest.postgres_file, "PostgreSQL"),
        "mysql": _archive(root, manifest.mysql_file, "MySQL"),
        "redis": _archive(root, manifest.redis_file, "Redis"),
    }
    if manifest.object_archive is not None:
        archives["objects"] = _archive(root, manifest.object_archive_file, "Object")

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
