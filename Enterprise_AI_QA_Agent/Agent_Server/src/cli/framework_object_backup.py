"""Archive declared private RustFS objects or restore missing original URIs."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_consistent_backup import (
    FrameworkBackupClosure, backup_tool_artifact_objects, capture_backup_closure, write_backup_closure,
    backup_external_object_uris,
)
from src.runtime.framework_object_backup import (
    ObjectBackupReference, backup_framework_objects, restore_framework_objects,
)
from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory, backup_database_inventory_objects
from src.runtime.framework_local_file_backup import backup_local_files
from src.schemas.runtime_binding import RuntimeCheckpointSource


async def execute(args):
    settings = get_settings()
    if args.command == "capture-tool-artifact-closure":
        if args.output.exists():
            raise FileExistsError("Backup closure output already exists")
        if not args.output.parent.is_dir():
            raise FileNotFoundError("Backup closure output directory does not exist")
        source = RuntimeCheckpointSource.model_validate_json(args.source.read_text(encoding="utf-8-sig"))
        checkpoint_config = json.loads(args.checkpoint_config.read_text(encoding="utf-8-sig"))
        if not isinstance(checkpoint_config, dict):
            raise ValueError("Checkpoint config must be a JSON object")
        closure = await capture_backup_closure(settings, source=source, checkpoint_config=checkpoint_config)
        digest = write_backup_closure(args.output, closure)
        return {
            "closure_schema_version": closure.schema_version,
            "closure_sha256": digest,
            "checkpoint_count": len(closure.checkpoint_ids),
            "model_evidence_object_reference_count": len(closure.model_evidence_objects),
            "tool_artifact_reference_count": len(closure.tool_artifact_references),
        }

    storage = ArtifactStorageService(settings)
    try:
        if args.command == "dump":
            if args.reference.exists():
                raise FileExistsError("Object backup reference already exists")
            values = json.loads(args.objects.read_text(encoding="utf-8-sig"))
            if not isinstance(values, list):
                raise ValueError("Object backup input must be a list of URI/SHA/size references")
            reference = await backup_framework_objects(storage, values, args.archive)
            with args.reference.open("x", encoding="utf-8") as stream:
                stream.write(reference.model_dump_json(indent=2))
            return reference.model_dump(mode="json")
        if args.command in {"dump-tool-artifacts", "dump-database-inventory"}:
            if args.command == "dump-tool-artifacts":
                selected = FrameworkBackupClosure.model_validate_json(args.closure.read_text(encoding="utf-8-sig"))
                writer = backup_tool_artifact_objects
                external_objects = any(item.path.startswith("rustfs://") for item in selected.tool_artifact_references)
                allowed_buckets = tuple(getattr(args, "buckets", None) or (settings.storage.rustfs_bucket,))
            else:
                selected = FrameworkDatabaseBackupInventory.model_validate_json(args.inventory.read_text(encoding="utf-8-sig"))
                writer = backup_database_inventory_objects
                external_objects = bool(backup_external_object_uris(selected))
                allowed_buckets = tuple(getattr(args, "buckets", None) or (settings.storage.rustfs_bucket,))
            local_archive = getattr(args, "local_archive", None)
            local_reference = getattr(args, "local_reference", None)
            local_files = tuple(getattr(selected, "local_file_references", ())) if args.command == "dump-database-inventory" else ()
            present_local_files = tuple(item for item in local_files if item.status == "present")
            output_paths = [path for path in (args.archive, getattr(args, "reference", None), local_archive, local_reference)
                if path is not None]
            resolved_output_paths = [Path(path).resolve() for path in output_paths]
            if len(resolved_output_paths) != len(set(resolved_output_paths)):
                raise ValueError("Backup output paths must be different")
            if bool(local_archive) != bool(local_reference):
                raise ValueError("--local-archive and --local-reference must be provided together")
            if present_local_files and (local_archive is None or local_reference is None):
                raise ValueError("Present local inventory files require --local-archive and --local-reference")
            if local_archive is not None:
                if local_archive.exists() or local_reference.exists():
                    raise FileExistsError("Local file backup output already exists")
                if local_archive.resolve() == local_reference.resolve():
                    raise ValueError("Local file archive and reference paths must be different")
                if not local_archive.parent.is_dir() or not local_reference.parent.is_dir():
                    raise FileNotFoundError("Local file backup output directory does not exist")
            if local_archive is not None and not present_local_files:
                raise ValueError("Local file backup outputs require present inventory files")
            if args.archive.exists():
                raise FileExistsError("Object backup archive already exists")
            if external_objects:
                if args.reference is None:
                    raise ValueError("--reference is required when the closure contains RustFS objects")
                if args.reference.exists():
                    raise FileExistsError("Object backup reference already exists")
                if args.reference.resolve() == args.archive.resolve():
                    raise ValueError("Archive and reference paths must be different")
                if not args.reference.parent.is_dir():
                    raise FileNotFoundError("Object backup reference directory does not exist")
            reference = await writer(storage, selected, args.archive, bucket_names=allowed_buckets)
            local_result = {}
            if local_archive is not None:
                local_reference_value = await backup_local_files(present_local_files, local_archive)
                with local_reference.open("x", encoding="utf-8") as stream:
                    stream.write(local_reference_value.model_dump_json(indent=2))
                local_result = {"local_archive_created": True, "local_file_count": local_reference_value.file_count,
                    "local_archive_sha256": local_reference_value.archive_sha256}
            if reference is None:
                return {"archive_created": False, "object_count": 0, **local_result}
            with args.reference.open("x", encoding="utf-8") as stream:
                stream.write(reference.model_dump_json(indent=2))
            return {"archive_created": True, **reference.model_dump(mode="json"), **local_result}
        reference = ObjectBackupReference.model_validate_json(args.reference.read_text(encoding="utf-8-sig"))
        return await restore_framework_objects(storage, args.archive, reference)
    finally:
        await storage.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("dump", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--archive", type=Path, required=True, help="Private object ZIP archive")
        command.add_argument("--reference", type=Path, required=True, help="Archive SHA/size reference")
        if name == "dump":
            command.add_argument("--objects", type=Path, required=True, help="Private JSON list of URI/SHA/size references")
    artifact_dump = commands.add_parser("dump-tool-artifacts",
        help="Archive RustFS objects selected by a captured ToolArtifact closure")
    artifact_dump.add_argument("--closure", type=Path, required=True, help="Private captured backup closure JSON")
    artifact_dump.add_argument("--archive", type=Path, required=True, help="Private object ZIP archive")
    artifact_dump.add_argument("--reference", type=Path,
        help="Output archive SHA/size reference; required when the closure contains RustFS objects")
    artifact_dump.add_argument("--bucket", dest="buckets", action="append",
        help="Explicit allowed RustFS bucket; repeat for multiple buckets (default: configured primary bucket)")
    inventory_dump = commands.add_parser("dump-database-inventory",
        help="Archive all model and ToolArtifact objects in a database reference inventory")
    inventory_dump.add_argument("--inventory", type=Path, required=True, help="Private database inventory JSON")
    inventory_dump.add_argument("--archive", type=Path, required=True, help="Private object ZIP archive")
    inventory_dump.add_argument("--reference", type=Path,
        help="Output archive SHA/size reference; required for any external object")
    inventory_dump.add_argument("--bucket", dest="buckets", action="append",
        help="Explicit allowed RustFS bucket; repeat for multiple buckets (default: configured primary bucket)")
    inventory_dump.add_argument("--local-archive", type=Path,
        help="Output archive for present local ToolArtifact files")
    inventory_dump.add_argument("--local-reference", type=Path,
        help="Output integrity reference for the local file archive")
    closure_capture = commands.add_parser("capture-tool-artifact-closure",
        help="Capture a read-only backup closure for an existing checkpoint")
    closure_capture.add_argument("--source", type=Path, required=True,
        help="RuntimeCheckpointSource JSON without owner credentials")
    closure_capture.add_argument("--checkpoint-config", type=Path, required=True,
        help="Checkpoint config JSON for the selected checkpoint")
    closure_capture.add_argument("--output", type=Path, required=True,
        help="New private closure JSON file; existing files are never replaced")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        # Object URIs, credentials, payloads and SDK response bodies stay out
        # of CLI diagnostics. The library preserves the original exception.
        print(f"framework_object_backup_failed operation={args.command} error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
