"""Archive or restore explicitly selected compatibility Runner files."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_runner_backup import (
    RunnerBackupReference,
    backup_runner_files,
    restore_runner_files,
)
from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory


def _artifact_references(path: Path | None):
    if path is None:
        return ()
    inventory = FrameworkDatabaseBackupInventory.model_validate_json(
        path.read_text(encoding="utf-8-sig"))
    return tuple(item for item in inventory.runner_artifact_references if item.status == "present")


def _artifact_destinations(path: Path | None):
    if path is None:
        return None
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or any(not isinstance(key, str) or not isinstance(value, str)
        for key, value in payload.items()):
        raise ValueError("Runner artifact destinations JSON must map artifact IDs to paths")
    return payload


async def execute(args):
    if args.command == "dump":
        if args.archive.exists() or args.reference.exists():
            raise FileExistsError("Runner backup output already exists")
        if args.archive.resolve() == args.reference.resolve():
            raise ValueError("Runner archive and reference paths must be different")
        if not args.archive.parent.is_dir() or not args.reference.parent.is_dir():
            raise FileNotFoundError("Runner backup output directory does not exist")
        sources = [("server_state", path) for path in (args.state or ())]
        sources.extend(("runner_journal", path) for path in (args.journal or ()))
        artifact_references = _artifact_references(getattr(args, "artifact_inventory", None))
        reference = await backup_runner_files(sources, args.archive,
            artifact_references=artifact_references)
        with args.reference.open("x", encoding="utf-8") as stream:
            stream.write(reference.model_dump_json(indent=2))
        return reference.model_dump(mode="json")

    if args.command != "restore":
        raise ValueError("Unsupported Runner backup command")
    if not args.reference.is_file():
        raise FileNotFoundError("Runner backup reference does not exist")
    reference = RunnerBackupReference.model_validate_json(
        args.reference.read_text(encoding="utf-8-sig")
    )
    return await restore_runner_files(args.archive, reference, args.destination_root,
        artifact_references=_artifact_references(getattr(args, "artifact_inventory", None)),
        artifact_destinations=_artifact_destinations(getattr(args, "artifact_destinations", None)))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    dump = commands.add_parser("dump", help="Archive explicit Runner JSON/SQLite files")
    dump.add_argument("--state", action="append", type=Path,
        help="Explicit Runner JSON state file; may be repeated")
    dump.add_argument("--journal", action="append", type=Path,
        help="Explicit Runner SQLite journal; may be repeated")
    dump.add_argument("--archive", type=Path, required=True, help="New private Runner ZIP archive")
    dump.add_argument("--reference", type=Path, required=True, help="New archive integrity reference JSON")
    dump.add_argument("--artifact-inventory", type=Path,
        help="Optional database inventory JSON; archives its present Runner local artifacts")
    restore = commands.add_parser("restore", help="Restore Runner files below a caller-owned root")
    restore.add_argument("--archive", type=Path, required=True, help="Runner ZIP archive")
    restore.add_argument("--reference", type=Path, required=True, help="Archive integrity reference JSON")
    restore.add_argument("--destination-root", type=Path, required=True,
        help="Existing root; files are restored under server_state/ or runner_journal/")
    restore.add_argument("--artifact-inventory", type=Path,
        help="Optional database inventory JSON; restores present Runner artifacts to frozen paths")
    restore.add_argument("--artifact-destinations", type=Path,
        help="Optional JSON map of artifact IDs to explicit targets below destination root")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        print(f"framework_runner_backup_failed operation={args.command} error_type={type(exc).__name__}",
            file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
