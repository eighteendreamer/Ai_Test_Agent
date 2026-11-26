"""Archive a trusted PostgreSQL database or restore it into an empty database."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import shutil
import sys

from src.core.config import get_settings
from src.runtime.framework_postgres_backup import (
    PostgresBackupReference, backup_postgres_database, restore_postgres_database,
)


def native_postgres_command(tool: str, container: str | None, *, container_port: int = 5432) -> tuple[str, ...]:
    if isinstance(container_port, bool) or not isinstance(container_port, int) or not 1 <= container_port <= 65535:
        raise ValueError("PostgreSQL container port must be an integer between 1 and 65535")
    if not container:
        return (tool,)
    docker = shutil.which("docker")
    if docker is None:
        raise FileNotFoundError("Docker CLI is unavailable")
    # Settings contain the host-mapped endpoint.  A docker exec process is
    # inside the selected container, so its PostgreSQL port must be explicit
    # instead of inheriting the host mapping.
    return (docker, "exec", "--interactive", "--env", f"PGPORT={container_port}", *(part for key in (
        "PGHOST", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGCONNECT_TIMEOUT")
        for part in ("--env", key)), container, tool)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("dump", "restore"):
        command = commands.add_parser(name)
        command.add_argument("--archive", type=Path, required=True, help="Private PostgreSQL custom-format archive")
        command.add_argument("--reference", type=Path, required=True, help="Integrity metadata; contains no credentials")
        command.add_argument("--database", required=name == "restore", help="Explicit empty target for restore")
        command.add_argument("--docker-container", help="Use tools in an already running container; starts no service")
        command.add_argument("--docker-port", type=int, default=5432,
            help="PostgreSQL port inside the selected container (default: 5432)")
        command.add_argument("--timeout", type=int, default=120)
    args = parser.parse_args()
    try:
        settings = get_settings().model_copy(deep=True)
        if args.database:
            settings.database.postgres_database = args.database
        tool = "pg_dump" if args.command == "dump" else "pg_restore"
        command = native_postgres_command(tool, args.docker_container, container_port=args.docker_port)
        if args.command == "dump":
            if args.reference.exists():
                raise FileExistsError("PostgreSQL backup reference already exists")
            reference = backup_postgres_database(settings, args.archive, dump_command=command, timeout=args.timeout)
            with args.reference.open("x", encoding="utf-8") as stream:
                stream.write(reference.model_dump_json(indent=2))
            output = reference.command_output
            result = reference.model_dump(mode="json")
        else:
            reference = PostgresBackupReference.model_validate_json(args.reference.read_text(encoding="utf-8-sig"))
            output = restore_postgres_database(settings, args.archive, reference,
                restore_command=command, timeout=args.timeout)
            result = {"archive_sha256": reference.archive_sha256, "restored": True}
        result["diagnostic_stderr_bytes"] = len(output.stderr)
        print(json.dumps(result, sort_keys=True))
    except Exception as exc:
        # Validation input, command output and dump data can contain private
        # material. Operator library callers retain captured process streams.
        print(f"framework_postgres_backup_failed operation={args.command} error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
