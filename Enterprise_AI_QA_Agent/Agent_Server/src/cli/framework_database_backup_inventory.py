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
    backup_postgres_recovery_point,
)
from src.runtime.framework_consistent_backup import write_backup_closure
from src.schemas.runtime_binding import RuntimeCheckpointSource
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
    selection_paths = tuple(getattr(args, name, None) for name in ("checkpoint_source", "checkpoint_config", "closure_output"))
    selected = any(path is not None for path in selection_paths)
    if selected and (archive is None or any(path is None for path in selection_paths)):
        raise ValueError("Selected closure requires paired archive, checkpoint source/config and closure output")
    if archive is None and getattr(args, "postgres_docker_container", None):
        raise ValueError("PostgreSQL container selection requires paired archive capture")
    if (archive is None) != (reference_path is None):
        raise ValueError("Paired capture requires both PostgreSQL archive and reference paths")
    if archive is not None:
        paths = (args.output, archive, reference_path) + ((args.closure_output,) if selected else ())
        if len({path.resolve() for path in paths}) != len(paths):
            raise ValueError("Paired capture paths must be different")
        if any(path.exists() for path in paths):
            raise FileExistsError("Paired capture output already exists")
        if any(not path.parent.is_dir() for path in paths):
            raise FileNotFoundError("Paired capture output directory does not exist")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    options = dict(
        runner_state_paths=tuple(getattr(args, "runner_state", None) or ()),
        runner_journal_paths=tuple(getattr(args, "runner_journal", None) or ()),
        runner_local_roots=tuple(getattr(args, "runner_local_root", None) or ()),
        include_work_activity=getattr(args, "include_work_activity", False),
    )
    if archive is None:
        inventory = await capture_database_backup_inventory(settings, **options)
    else:
        command = native_postgres_command("pg_dump", getattr(args, "postgres_docker_container", None),
            container_port=getattr(args, "postgres_docker_port", 5432))
        if selected:
            source = RuntimeCheckpointSource.model_validate_json(args.checkpoint_source.read_text(encoding="utf-8-sig"))
            checkpoint_config = json.loads(args.checkpoint_config.read_text(encoding="utf-8-sig"))
            if not isinstance(checkpoint_config, dict):
                raise ValueError("Checkpoint config must be a JSON object")
            pg, inventory, closure = await asyncio.to_thread(backup_postgres_recovery_point, settings, archive,
                source=source, checkpoint_config=checkpoint_config, dump_command=command,
                **options)
        else:
            pg, inventory = await asyncio.to_thread(backup_postgres_database_with_inventory, settings, archive,
                dump_command=command, **options)
    digest = write_database_backup_inventory(args.output, inventory)
    if reference_path is not None:
        with reference_path.open("x", encoding="utf-8") as stream:
            stream.write(pg.model_dump_json(indent=2))
    result = {"inventory_schema_version": inventory.schema_version, "inventory_sha256": digest,
        "session_count": len(inventory.session_ids), "binding_count": len(inventory.runtime_bindings),
        "checkpoint_scope_count": len(inventory.checkpoint_scopes),
        "unbound_scope_count": sum(item.binding_id is None for item in inventory.checkpoint_scopes),
        "checkpoint_count": sum(len(item.checkpoint_parents) for item in inventory.checkpoint_scopes),
        "model_reference_count": len(inventory.model_evidence_objects),
        "model_call_activity_captured":inventory.model_call_activity_captured,
        "model_call_reference_count":len(inventory.model_call_references),
        "approval_application_captured":inventory.approval_application_captured,
        "artifact_reference_count": len(inventory.tool_artifact_references),
        "api_document_reference_count": len(inventory.api_document_references),
        "document_operation_reference_count": len(inventory.document_operation_references),
        "generation_object_reference_count": len(inventory.generation_object_references),
        "local_file_reference_count": len(inventory.local_file_references),
        "runner_artifact_reference_count": len(inventory.runner_artifact_references)}
    if inventory.schema_version >= 7:
        result.update(unbound_task_reference_count=len(inventory.unbound_task_references),
            tool_job_activity_captured=inventory.table_presence["tool_job"],
            tool_job_reference_count=len(inventory.tool_job_references))
    if selected:
        result.update(closure_schema_version=closure.schema_version,
            closure_sha256=write_backup_closure(args.closure_output, closure))
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-database", required=True, help="Explicit source database; reads configured table names")
    parser.add_argument("--output", type=Path, required=True, help="New private inventory JSON file; never replaces evidence")
    parser.add_argument("--include-work-activity", action="store_true",
        help="Include unbound tasks and ToolJobs in private inventory v7 (v8 with a paired dump)")
    parser.add_argument("--postgres-archive", type=Path, help="Explicit paired native PG dump in the inventory's exported snapshot")
    parser.add_argument("--postgres-reference", type=Path, help="New integrity reference for the paired PG dump")
    parser.add_argument("--postgres-docker-container", help="Use pg_dump in an already running container; starts no service")
    parser.add_argument("--postgres-docker-port", type=int, default=5432,
        help="PostgreSQL port inside the selected container (default: 5432)")
    parser.add_argument("--checkpoint-source", type=Path, help="Explicit private checkpoint source; requires closure output/config and paired archive")
    parser.add_argument("--checkpoint-config", type=Path, help="Concrete checkpoint config for the selected closure")
    parser.add_argument("--closure-output", type=Path, help="New selected closure JSON from the same exported snapshot")
    parser.add_argument("--runner-state", action="append", type=Path,
        help="Explicit compatibility Runner JSON state file; may be repeated")
    parser.add_argument("--runner-journal", action="append", type=Path,
        help="Explicit compatibility Runner SQLite journal; may be repeated")
    parser.add_argument("--runner-local-root", action="append", type=Path,
        help="Explicit root permitted for observing Runner local artifact files; may be repeated")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        print(f"framework_database_backup_inventory_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
