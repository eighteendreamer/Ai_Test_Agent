"""Restore a verified multi-store manifest into explicitly named empty targets."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from redis.asyncio import Redis

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_backup_restore import restore_backup_manifest


async def execute(args):
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    settings.database.mysql_database = args.mysql_database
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
    parser.add_argument("--timeout", type=int, default=120)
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
