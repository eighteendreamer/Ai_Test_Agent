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
from src.runtime.framework_object_backup import (
    ObjectBackupReference, backup_framework_objects, restore_framework_objects,
)


async def execute(args):
    storage = ArtifactStorageService(get_settings())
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
