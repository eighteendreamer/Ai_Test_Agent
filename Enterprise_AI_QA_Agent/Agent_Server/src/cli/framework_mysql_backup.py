"""Archive declared InnoDB tables or restore trusted SQL into an empty MySQL DB."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.runtime.framework_mysql_backup import MySQLBackupReference, backup_mysql_tables, restore_mysql_tables


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("dump", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--archive", type=Path, required=True, help="Private native MySQL SQL archive")
        command.add_argument("--reference", type=Path, required=True, help="Archive integrity and declared inventory")
        command.add_argument("--database", required=True, help="Explicit source or empty target database")
        command.add_argument("--client-options", required=True, help="Private option file readable by the native client")
        command.add_argument("--docker-container", help="Use installed clients in an already running container")
        command.add_argument("--timeout", type=int, default=120)
        if name == "dump":
            command.add_argument("--tables", type=Path, required=True, help="Private JSON list of declared InnoDB tables")
    args = parser.parse_args()
    configure_logging()
    try:
        settings = get_settings().model_copy(deep=True)
        settings.database.mysql_database = args.database
        prefix = []
        if args.docker_container:
            docker = shutil.which("docker")
            if not docker:
                raise FileNotFoundError("Docker CLI is unavailable")
            prefix = [docker, "exec", "--interactive", args.docker_container]
        tool = "mysqldump" if args.command == "dump" else "mysql"
        options = {"client_options": args.client_options, "timeout": args.timeout}
        if args.command == "dump":
            if args.reference.exists():
                raise FileExistsError("MySQL backup reference already exists")
            tables = json.loads(args.tables.read_text(encoding="utf-8-sig"))
            if not isinstance(tables, list):
                raise ValueError("MySQL backup requires a declared table list")
            reference = backup_mysql_tables(settings, tables, args.archive, dump_command=(*prefix, tool), **options)
            with args.reference.open("x", encoding="utf-8") as stream:
                stream.write(reference.model_dump_json(indent=2))
            output = reference.command_output
            result = reference.model_dump(mode="json")
        else:
            reference = MySQLBackupReference.model_validate_json(args.reference.read_text(encoding="utf-8-sig"))
            output = restore_mysql_tables(settings, args.archive, reference, restore_command=(*prefix, tool), **options)
            result = {"archive_sha256": reference.archive_sha256, "restored": True}
        result["diagnostic_stderr_bytes"] = len(output.stderr)
        print(json.dumps(result, sort_keys=True))
    except Exception as exc:
        # SQL, table inventory, connection details and native output are private.
        print(f"framework_mysql_backup_failed operation={args.command} error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
