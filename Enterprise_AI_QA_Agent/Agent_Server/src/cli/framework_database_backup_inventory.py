"""Capture private database reference facts; never back up, restore or quiesce."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory, write_database_backup_inventory


async def execute(args):
    if args.output.exists():
        raise FileExistsError("Database inventory output already exists")
    if not args.output.parent.is_dir():
        raise FileNotFoundError("Database inventory output directory does not exist")
    if not args.postgres_database.strip():
        raise ValueError("Explicit source database is required for inventory capture")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    inventory = await capture_database_backup_inventory(settings)
    digest = write_database_backup_inventory(args.output, inventory)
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
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        print(f"framework_database_backup_inventory_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
