"""Restore a verified multi-store manifest into explicitly named empty targets."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import shutil
import sys

from redis.asyncio import Redis

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_backup_restore import restore_backup_manifest


def _restore_command(tool: str, container: str | None, *, container_port: int = 5432) -> tuple[str, ...]:
    if isinstance(container_port, bool) or not isinstance(container_port, int) or not 1 <= container_port <= 65535:
        raise ValueError("PostgreSQL container port must be an integer between 1 and 65535")
    if not container:
        return (tool,)
    docker = shutil.which("docker")
    if docker is None:
        raise FileNotFoundError("Docker CLI is unavailable")
    # Match the existing PostgreSQL/MySQL operator CLIs: use installed clients
    # in an explicitly selected running container, never create/start a service.
    environment = tuple(part for key in (
        "PGHOST", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGCONNECT_TIMEOUT")
        for part in ("--env", key)) if tool == "pg_restore" else ()
    port = ("--env", f"PGPORT={container_port}") if tool == "pg_restore" else ()
    return (docker, "exec", "--interactive", *port, *environment, container, tool)


def _runner_artifact_destinations(path: Path | None):
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or any(not isinstance(key, str) or not isinstance(value, str)
        for key, value in payload.items()):
        raise ValueError("Runner artifact destinations JSON must map artifact IDs to paths")
    return payload


def _local_artifact_destinations(path: Path | None):
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or any(not isinstance(key, str) or not isinstance(value, str)
        for key, value in payload.items()):
        raise ValueError("Local artifact destinations JSON must map artifact IDs to paths")
    return payload


async def execute(args):
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    settings.database.mysql_database = args.mysql_database
    postgres_command = _restore_command("pg_restore", args.postgres_docker_container,
        container_port=getattr(args, "postgres_docker_port", 5432))
    mysql_command = _restore_command("mysql", args.mysql_docker_container)
    redis = Redis.from_url(settings.database.redis_url, decode_responses=False)
    storage = ArtifactStorageService(settings)
    try:
        actual_database = redis.connection_pool.connection_kwargs.get("db", 0)
        if args.redis_database < 0 or args.redis_database != actual_database:
            raise ValueError("Explicit Redis database differs from configured connection")
        return await restore_backup_manifest(
            settings,
            args.manifest,
            redis_client=redis,
            mysql_client_options=args.mysql_client_options,
            object_storage=storage,
            postgres_restore_command=postgres_command,
            mysql_restore_command=mysql_command,
            runner_destination_root=getattr(args, "runner_destination_root", None),
            runner_artifact_destinations=_runner_artifact_destinations(
                getattr(args, "runner_artifact_destinations", None)),
            local_file_destination_root=getattr(args, "local_file_destination_root", None),
            local_artifact_destinations=_local_artifact_destinations(
                getattr(args, "local_artifact_destinations", None)),
            require_quiescence=getattr(args, "require_quiescence", False),
            require_retention_complete=getattr(args, "require_retention_complete", False),
            timeout=args.timeout,
        )
    finally:
        await redis.aclose()
        await storage.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Verified multi-store backup manifest")
    parser.add_argument("--postgres-database", required=True, help="Explicit empty PostgreSQL target database")
    parser.add_argument("--mysql-database", required=True, help="Explicit empty MySQL target database")
    parser.add_argument("--mysql-client-options", required=True,
        help="Private option file readable by the native MySQL client")
    parser.add_argument("--redis-database", type=int, required=True,
        help="Redis database; must equal the configured Redis URL database")
    parser.add_argument("--require-quiescence", action="store_true",
        help="Fail unless the manifest carries verified schema v3 quiescence evidence")
    parser.add_argument("--require-retention-complete", action="store_true",
        help="Fail unless the manifest's read-only retention audit is complete")
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--runner-destination-root", type=Path,
        help="Existing root for manifest-declared Runner state/journal files")
    parser.add_argument("--runner-artifact-destinations", type=Path,
        help="Optional JSON map of Runner artifact IDs to targets below the Runner destination root")
    parser.add_argument("--local-file-destination-root", type=Path,
        help="Existing root for manifest-declared local ToolArtifact files")
    parser.add_argument("--local-artifact-destinations", type=Path,
        help="Optional JSON map of local artifact IDs to targets below the local file root")
    parser.add_argument("--postgres-docker-container",
        help="Use pg_restore in an already running container; starts no service")
    parser.add_argument("--postgres-docker-port", type=int, default=5432,
        help="PostgreSQL port inside the selected container (default: 5432)")
    parser.add_argument("--mysql-docker-container",
        help="Use mysql in an already running container; private options must be readable there")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        # Archive contents, credentials and native command streams stay private.
        print(f"framework_backup_restore_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
