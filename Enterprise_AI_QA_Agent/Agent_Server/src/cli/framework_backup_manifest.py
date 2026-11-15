"""Bind existing database, closure and object archive references."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_backup_manifest import (
    FrameworkBackupManifest, FrameworkBackupQuiescenceEvidence, write_backup_manifest,
)
from src.runtime.framework_consistent_backup import FrameworkBackupClosure
from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory
from src.runtime.framework_mysql_backup import MySQLBackupReference
from src.runtime.framework_object_backup import ObjectBackupReference
from src.runtime.framework_postgres_backup import PostgresBackupReference
from src.runtime.framework_redis_backup import RedisBackupReference
from src.runtime.framework_runner_backup import RunnerBackupReference
from src.runtime.framework_local_file_backup import LocalFileBackupReference


async def execute(args):
    if args.output.exists():
        raise FileExistsError("Backup manifest destination already exists")
    if not args.output.parent.is_dir():
        raise FileNotFoundError("Backup manifest destination directory does not exist")

    closure = FrameworkBackupClosure.model_validate_json(args.closure.read_text(encoding="utf-8-sig"))
    captured_at = datetime.fromisoformat(args.captured_at)
    if captured_at.tzinfo is None:
        raise ValueError("--captured-at must include a timezone")
    postgres = PostgresBackupReference.model_validate_json(
        args.postgres_reference.read_text(encoding="utf-8-sig")
    )
    mysql = MySQLBackupReference.model_validate_json(
        args.mysql_reference.read_text(encoding="utf-8-sig")
    )
    redis = RedisBackupReference.model_validate_json(
        args.redis_reference.read_text(encoding="utf-8-sig")
    )
    object_archive = None
    runner_archive = None
    local_file_archive = None
    inventory_fields = {}
    inventory_path = getattr(args, "database_inventory", None)
    if inventory_path is not None:
        facts = FrameworkDatabaseBackupInventory.model_validate_json(inventory_path.read_text(encoding="utf-8-sig"))
        inventory_fields = {"schema_version": 2, "database_inventory": facts,
            "database_inventory_file": getattr(args, "database_inventory_file", "database-inventory.json"),
            "database_inventory_sha256": hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest()}
    quiescence_path = getattr(args, "quiescence_evidence", None)
    quiescence_fields = {}
    quiescence = None
    if quiescence_path is not None:
        quiescence_path = Path(quiescence_path).resolve()
        output_root = args.output.parent.resolve()
        if not quiescence_path.is_file() or quiescence_path.parent != output_root:
            raise ValueError("Quiescence evidence must be an existing file beside the manifest")
        quiescence = FrameworkBackupQuiescenceEvidence.model_validate_json(
            quiescence_path.read_text(encoding="utf-8-sig"))
        quiescence_fields = {"schema_version": 3,
            "quiescence_evidence_file": quiescence_path.name,
            "quiescence_evidence_sha256": hashlib.sha256(quiescence_path.read_bytes()).hexdigest()}
    if args.object_reference is not None:
        object_archive = ObjectBackupReference.model_validate_json(
            args.object_reference.read_text(encoding="utf-8-sig")
        )
    runner_reference = getattr(args, "runner_reference", None)
    if runner_reference is not None:
        runner_archive = RunnerBackupReference.model_validate_json(
            runner_reference.read_text(encoding="utf-8-sig")
        )
    local_reference = getattr(args, "local_file_reference", None)
    if local_reference is not None:
        local_file_archive = LocalFileBackupReference.model_validate_json(
            local_reference.read_text(encoding="utf-8-sig")
        )
    manifest = FrameworkBackupManifest(
        manifest_id=args.manifest_id,
        captured_at=captured_at,
        postgres=postgres,
        mysql=mysql,
        redis=redis,
        closure=closure,
        closure_file=args.closure_file,
        postgres_file=getattr(args, "postgres_file", "postgres.dump"),
        mysql_file=getattr(args, "mysql_file", "mysql.sql"),
        redis_file=getattr(args, "redis_file", "redis.zip"),
        closure_sha256=hashlib.sha256(
            closure.model_dump_json(indent=2).encode("utf-8")
        ).hexdigest(),
        object_archive=object_archive,
        object_archive_file=args.object_archive_file,
        runner_archive=runner_archive,
        runner_archive_file=getattr(args, "runner_archive_file", None),
        local_file_archive=local_file_archive,
        local_file_archive_file=getattr(args, "local_file_archive_file", None),
        **{**inventory_fields, **quiescence_fields},
    )
    if quiescence is not None:
        manifest.validate_quiescence_evidence(quiescence)
    digest = write_backup_manifest(args.output, manifest)
    return {"manifest_id": manifest.manifest_id, "manifest_sha256": digest}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest-id", required=True, help="Immutable operator manifest identity")
    parser.add_argument("--captured-at", default=datetime.now(timezone.utc).isoformat(),
        help="Capture timestamp including timezone")
    parser.add_argument("--postgres-reference", type=Path, required=True)
    parser.add_argument("--mysql-reference", type=Path, required=True)
    parser.add_argument("--redis-reference", type=Path, required=True)
    parser.add_argument("--closure", type=Path, required=True, help="Captured FrameworkBackupClosure JSON")
    parser.add_argument("--closure-file", default="closure.json")
    parser.add_argument("--postgres-file", default="postgres.dump")
    parser.add_argument("--mysql-file", default="mysql.sql")
    parser.add_argument("--redis-file", default="redis.zip")
    parser.add_argument("--object-reference", type=Path)
    parser.add_argument("--object-archive-file")
    parser.add_argument("--runner-reference", type=Path,
        help="Runner JSON/SQLite archive reference JSON")
    parser.add_argument("--runner-archive-file", help="Runner archive path relative to the manifest")
    parser.add_argument("--local-file-reference", type=Path,
        help="Local ToolArtifact file archive reference JSON")
    parser.add_argument("--local-file-archive-file", help="Local file archive path relative to the manifest")
    parser.add_argument("--database-inventory", type=Path,
        help="Explicit database inventory input; opts into manifest v2, requires a compatible maintenance reader")
    parser.add_argument("--database-inventory-file", default="database-inventory.json")
    parser.add_argument("--quiescence-evidence", type=Path,
        help="Existing v3 quiescence evidence JSON beside the output manifest")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        print(f"framework_backup_manifest_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
