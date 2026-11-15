"""Operator-only PostgreSQL archives; no runtime route or recovery scheduler.

PostgreSQL 18 pg_dump --snapshot and pg_restore --single-transaction own the
schema, sequence, bytea and Delta storage formats.  Export the whole database
so historical bindings, pending writes and application journals stay together.
Object storage, other databases and immutable releases need the deployment's
separate retention/cutover protocol (integration plan 14.3).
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

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr

from src.infrastructure.postgres_runtime import postgres_connect


logger = logging.getLogger(__name__)


class PostgresBackupReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    archive_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: int = Field(gt=0, strict=True)
    source_database: str = Field(min_length=1)
    server_version: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    _command_output = PrivateAttr(default=None)

    @property
    def command_output(self) -> PostgresBackupOutput | None:
        """Private command streams; excluded from the serialized reference."""
        return self._command_output


@dataclass(frozen=True)
class PostgresBackupOutput:
    stdout: bytes = field(repr=False)
    stderr: bytes = field(repr=False)


class PostgresBackupProcessError(RuntimeError):
    """Keep command diagnostics available without logging private SQL or data."""

    def __init__(self, operation, returncode, stdout, stderr):
        self.operation, self.returncode = operation, returncode
        self.stdout, self.stderr = stdout, stderr
        super().__init__(f"PostgreSQL {operation} failed (exit {returncode}); inspect captured command diagnostics")


def _environment(settings):
    db = settings.database
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update(PGHOST=db.postgres_host, PGPORT=str(db.postgres_port), PGUSER=db.postgres_user,
        PGPASSWORD=db.postgres_password, PGDATABASE=db.postgres_database,
        PGCONNECT_TIMEOUT=str(max(1, int(db.postgres_connect_timeout_seconds))))
    return env


def _run(command, settings, *, operation, stdin=None, stdout=subprocess.PIPE, timeout=120):
    try:
        result = subprocess.run(command, env=_environment(settings), stdin=stdin, stdout=stdout,
            stderr=subprocess.PIPE, timeout=timeout, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.error("framework_postgres_backup_command_unsettled", extra={"operation": operation,
            "error_type": type(exc).__name__})
        raise
    captured_stdout = result.stdout or b""
    if result.returncode and stdout != subprocess.PIPE:
        stdout.flush()
        stdout.seek(0)
        captured_stdout = stdout.read()
    output = PostgresBackupOutput(captured_stdout, result.stderr or b"")
    if result.returncode:
        logger.error("framework_postgres_backup_command_failed", extra={"operation": operation,
            "returncode": result.returncode, "stderr_bytes": len(output.stderr)})
        raise PostgresBackupProcessError(operation, result.returncode, output.stdout, output.stderr)
    if output.stderr:
        logger.warning("framework_postgres_backup_command_diagnostic", extra={"operation": operation,
            "stderr_bytes": len(output.stderr)})
    return output


def backup_postgres_database(settings, destination: Path, *, dump_command=("pg_dump",), timeout=120, snapshot_reader=None):
    """Archive a trusted database to a new private file without overwriting it.

    The command prefix may select already-installed tools in an existing
    container; it is an operator input, never derived from a task or binding.
    Credentials pass through environment variables only.  The dump itself is
    private recovery data, including original authority rows, never a log.
    A maintenance snapshot_reader may inspect this read-only cursor before
    pg_dump imports the same exported snapshot; it must not commit or write.
    """
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("PostgreSQL backup destination already exists")
    temporary = None
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            cur.execute("SELECT pg_export_snapshot() AS snapshot, current_database() AS database, "
                "current_setting('server_version') AS version")
            snapshot = cur.fetchone()
            if snapshot_reader is not None:
                snapshot_reader(cur, snapshot["snapshot"])
            with tempfile.NamedTemporaryFile(dir=destination.parent, prefix=".postgres-backup-", delete=False) as stream:
                temporary = Path(stream.name)
                diagnostics = _run([*dump_command, "--format=custom", "--no-password",
                    "--lock-wait-timeout=10s", "--snapshot=" + snapshot["snapshot"]], settings,
                    operation="dump", stdout=stream, timeout=timeout)
                stream.flush()
                os.fsync(stream.fileno())
        with temporary.open("rb") as stream:
            reference = PostgresBackupReference(archive_sha256=hashlib.file_digest(stream, "sha256").hexdigest(),
                size_bytes=os.fstat(stream.fileno()).st_size, source_database=snapshot["database"],
                server_version=snapshot["version"], snapshot_id=snapshot["snapshot"])
        reference._command_output = diagnostics
        # The complete object is published atomically; a racing writer cannot
        # replace a previous archive. The tempfile is always removed below.
        os.link(temporary, destination)
        logger.info("framework_postgres_backup_created", extra={"archive_sha256": reference.archive_sha256,
            "size_bytes": reference.size_bytes, "snapshot_id": reference.snapshot_id})
        return reference
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _require_empty_database(settings):
    # The operator creates the target first. Never drop/clean existing objects.
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') "
            "OR EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') "
            "OR EXISTS (SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace "
            "WHERE n.nspname !~ '^pg_' AND n.nspname <> 'information_schema') "
            "OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspname !~ '^pg_' "
            "AND nspname NOT IN ('public','information_schema')) AS occupied")
        if cur.fetchone()["occupied"]:
            raise ValueError("PostgreSQL restore requires an empty database")


def validate_postgres_restore_target(settings):
    """Check the PostgreSQL target without reading or writing the archive."""

    _require_empty_database(settings)


def restore_postgres_database(settings, archive: Path, reference: PostgresBackupReference, *,
    restore_command=("pg_restore",), timeout=120,
):
    """Restore a trusted archive in one transaction into an empty target.

    Integrity is a byte check, not authentication of an untrusted SQL archive.
    Keep workers stopped until external assets and releases are verified.
    Existing claims/attempts and owner epochs are restored unchanged; the normal
    task claimant and fence continue to enforce authority after cutover.
    """
    reference = PostgresBackupReference.model_validate(reference)
    with Path(archive).open("rb") as stream:
        if (os.fstat(stream.fileno()).st_size != reference.size_bytes
            or hashlib.file_digest(stream, "sha256").hexdigest() != reference.archive_sha256):
            raise ValueError("PostgreSQL archive differs from its backup reference")
        stream.seek(0)
        _require_empty_database(settings)
        output = _run([*restore_command, "--dbname=" + settings.database.postgres_database,
            "--no-password", "--single-transaction", "--no-owner", "--no-acl"], settings,
            operation="restore", stdin=stream, timeout=timeout)
    logger.info("framework_postgres_backup_restored", extra={"archive_sha256": reference.archive_sha256,
        "size_bytes": reference.size_bytes})
    return output
