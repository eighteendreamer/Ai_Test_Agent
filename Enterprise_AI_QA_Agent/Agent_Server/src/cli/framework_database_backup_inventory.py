"""Capture private references with an optional same-snapshot PostgreSQL archive."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_database_backup_inventory import (
    capture_database_backup_inventory, write_database_backup_inventory, backup_postgres_database_with_inventory,
)
from src.cli.framework_postgres_backup import native_postgres_command


async def execute(args):
    if args.output.exists():
        raise FileExistsError("Database inventory output already exists")
    if not args.output.parent.is_dir():
        raise FileNotFoundError("Database inventory output directory does not exist")
    if not args.postgres_database.strip():
        raise ValueError("Explicit source database is required for inventory capture")
    archive = getattr(args, "postgres_archive", None)
    reference_path = getattr(args, "postgres_reference", None)
    if archive is None and getattr(args, "postgres_docker_container", None):
        raise ValueError("PostgreSQL container selection requires paired archive capture")
    if (archive is None) != (reference_path is None):
        raise ValueError("Paired capture requires both PostgreSQL archive and reference paths")
    if archive is not None:
        paths = (args.output, archive, reference_path)
        if len({path.resolve() for path in paths}) != 3:
            raise ValueError("Paired capture paths must be different")
        if any(path.exists() for path in paths):
            raise FileExistsError("Paired capture output already exists")
        if any(not path.parent.is_dir() for path in paths):
            raise FileNotFoundError("Paired capture output directory does not exist")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    if archive is None:
        inventory = await capture_database_backup_inventory(settings)
    else:
        pg, inventory = await asyncio.to_thread(backup_postgres_database_with_inventory, settings, archive,
            dump_command=native_postgres_command("pg_dump", getattr(args, "postgres_docker_container", None)))
    digest = write_database_backup_inventory(args.output, inventory)
    if reference_path is not None:
        with reference_path.open("x", encoding="utf-8") as stream:
            stream.write(pg.model_dump_json(indent=2))
    return {"inventory_schema_version": inventory.schema_version, "inventory_sha256": digest,
        "session_count": len(inventory.session_ids), "binding_count": len(inventory.runtime_bindings),
        "checkpoint_scope_count": len(inventory.checkpoint_scopes),
        "unbound_scope_count": sum(item.binding_id is None for item in inventory.checkpoint_scopes),
        "checkpoint_count": sum(len(item.checkpoint_parents) for item in inventory.checkpoint_scopes),
        "model_reference_count": len(inventory.model_evidence_objects),
        "artifact_reference_count": len(inventory.tool_artifact_references)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-database", required=True, help="Explicit source database; reads configured table names")
    parser.add_argument("--output", type=Path, required=True, help="New private inventory JSON file; never replaces evidence")
    parser.add_argument("--postgres-archive", type=Path, help="Explicit paired native PG dump in the inventory's exported snapshot")
    parser.add_argument("--postgres-reference", type=Path, help="New integrity reference for the paired PG dump")
    parser.add_argument("--postgres-docker-container", help="Use pg_dump in an already running container; starts no service")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        print(f"framework_database_backup_inventory_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
