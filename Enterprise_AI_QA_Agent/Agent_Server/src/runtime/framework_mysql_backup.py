"""Operator-only native archives of explicitly declared MySQL InnoDB tables.

Quiesce writers and DDL, prepare private client options and an empty target.
MySQL DDL implicitly commits: restore errors retain partial state for inspection,
never automatic DROP, overwrite or retry. This is not a cross-store snapshot.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import hashlib
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, model_validator

from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection


logger = logging.getLogger(__name__)


class MySQLBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    source_database: str = Field(min_length=1)
    server_version: str = Field(min_length=1)
    tables: tuple[str, ...] = Field(min_length=1)
    _command_output = PrivateAttr(default=None)

    @model_validator(mode="after")
    def explicit_inventory(self):
        if any(not value or "\x00" in value for value in self.tables) or len(set(self.tables)) != len(self.tables):
            raise ValueError("MySQL backup requires unique declared table names")
        return self

    @property
    def command_output(self):
        return self._command_output


@dataclass(frozen=True)
class MySQLBackupOutput:
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)


class MySQLBackupProcessError(RuntimeError):
    def __init__(self, operation, returncode, stdout, stderr):
        self.operation, self.returncode = operation, returncode
        self.stdout, self.stderr = stdout, stderr
        super().__init__(f"MySQL {operation} failed (exit {returncode}); inspect captured command diagnostics")


def _run(command, *, operation, stdin=None, stdout=subprocess.PIPE, timeout=120):
    # Passwords belong in the operator's private option file, not arguments or
    # MYSQL_PWD (deprecated/insecure in the installed MySQL 8.0 documentation).
    environment = {key: value for key, value in os.environ.items() if key.upper() != "MYSQL_PWD"}
    try:
        result = subprocess.run(command, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE,
            env=environment, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("framework_mysql_backup_command_unsettled", extra={"operation": operation,
            "error_type": type(exc).__name__})
        raise
    captured = result.stdout or b""
    if result.returncode and stdout != subprocess.PIPE:
        stdout.flush()
        stdout.seek(0)
        captured = stdout.read()
    output = MySQLBackupOutput(captured, result.stderr or b"")
    if result.returncode:
        logger.error("framework_mysql_backup_command_failed", extra={"operation": operation,
            "returncode": result.returncode, "stderr_bytes": len(output.stderr)})
        raise MySQLBackupProcessError(operation, result.returncode, output.stdout, output.stderr)
    if output.stderr:
        logger.warning("framework_mysql_backup_command_diagnostic", extra={"operation": operation,
            "stderr_bytes": len(output.stderr)})
    return output


def _connection_options(settings, client_options):
    if not str(client_options).strip():
        raise ValueError("MySQL native client requires a private option file")
    db = settings.database
    # --defaults-file must be the first native option. Settings explicitly own
    # endpoint/user/protocol, even if a prepared file contains other defaults.
    return ["--defaults-file=" + str(client_options), "--host=" + db.mysql_host,
        "--port=" + str(db.mysql_port), "--user=" + db.mysql_user, "--protocol=TCP",
        "--default-character-set=" + db.mysql_charset]


def _source_inventory(settings, tables):
    if not tables or any(not isinstance(name, str) or not name or "\x00" in name for name in tables) or len(set(tables)) != len(tables):
        raise ValueError("MySQL backup requires unique declared table names")
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT VERSION() AS version, DATABASE() AS db")
        source = cur.fetchone()
        cur.execute("SELECT TABLE_NAME AS name, ENGINE AS engine, TABLE_TYPE AS kind FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN (" + ",".join(["%s"] * len(tables)) + ")", tuple(tables))
        found = {row["name"]: row for row in cur.fetchall()}
    if set(found) != set(tables) or any(row["engine"] != "InnoDB" or row["kind"] != "BASE TABLE" for row in found.values()):
        raise ValueError("Every declared MySQL table must exist and use InnoDB")
    return source


def backup_mysql_tables(settings, tables, destination: Path, *, client_options,
    dump_command=("mysqldump",), timeout=120,
):
    """Use MySQL's single transaction for declared tables, never a SQL rewriter.

    Native schema/data/sequence/JSON/binary encoding remains authoritative.
    The caller coordinates this recovery point with PG, Redis, objects and
    releases, and keeps DDL stopped throughout the native dump.
    """
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("MySQL backup destination already exists")
    temporary = None
    try:
        source = _source_inventory(settings, tables)
        with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".mysql-backup-", delete=False) as stream:
            temporary = Path(stream.name)
            output = _run([*dump_command, *_connection_options(settings, client_options),
                "--single-transaction", "--quick", "--skip-lock-tables", "--skip-add-locks",
                "--skip-add-drop-table", "--no-tablespaces", "--set-gtid-purged=OFF", "--hex-blob",
                "--skip-column-statistics", "--", source["db"], *tables],
                operation="dump", stdout=stream, timeout=timeout)
            stream.flush()
            os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            reference = MySQLBackupReference(archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size, source_database=source["db"],
                server_version=source["version"], tables=tuple(tables))
        reference._command_output = output
        os.link(temporary, destination)
        logger.info("framework_mysql_backup_created", extra={"archive_sha256": reference.archive_sha256,
            "size_bytes": reference.size_bytes, "request_count": len(reference.tables)})
        return reference
    except Exception as exc:
        logger.error("framework_mysql_backup_failed", extra={"error_type": type(exc).__name__})
        raise
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _require_empty_database(settings):
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        # TABLES includes views; routines/events can exist without a table.
        cur.execute("SELECT (SELECT COUNT(*) FROM information_schema.TABLES WHERE TABLE_SCHEMA=DATABASE()) + "
            "(SELECT COUNT(*) FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA=DATABASE()) + "
            "(SELECT COUNT(*) FROM information_schema.EVENTS WHERE EVENT_SCHEMA=DATABASE()) AS total")
        if cur.fetchone()["total"]:
            raise ValueError("MySQL restore requires an empty database")


def validate_mysql_restore_target(settings):
    """Check the MySQL target without reading or writing the archive."""

    _require_empty_database(settings)


def restore_mysql_tables(settings, archive: Path, reference: MySQLBackupReference, *, client_options,
    restore_command=("mysql",), timeout=120,
):
    """Restore trusted native SQL into an empty database, with no --force.

    Integrity is not authentication of executable SQL. MySQL DDL cannot be
    rolled back as one transaction; on any error retain the target and both
    command streams. A partial target is rejected on the next invocation.
    """
    reference = MySQLBackupReference.model_validate(reference)
    try:
        with Path(archive).open("rb") as stream:
            if (os.fstat(stream.fileno()).st_size != reference.size_bytes
                or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
                raise ValueError("MySQL archive differs from its backup reference")
            stream.seek(0)
            _require_empty_database(settings)
            output = _run([*restore_command, *_connection_options(settings, client_options),
                "--binary-mode", "--batch", "--database=" + settings.database.mysql_database],
                operation="restore", stdin=stream, timeout=timeout)
        # A zero native exit proves SQL execution, not the promised inventory.
        # Reuse the same declared InnoDB contract; never delete a partial target.
        _source_inventory(settings, reference.tables)
        logger.info("framework_mysql_backup_restored", extra={"archive_sha256": reference.archive_sha256,
            "request_count": len(reference.tables)})
        return output
    except Exception as exc:
        logger.error("framework_mysql_restore_failed", extra={"archive_sha256": reference.archive_sha256,
            "error_type": type(exc).__name__})
        raise
