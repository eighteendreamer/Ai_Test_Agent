"""Read-only consistency closure for a framework backup point.

The closure is deliberately smaller than a restore writer.  It records the
identities that must be copied together so a deployment cannot mistake one
final checkpoint blob for a recoverable approval or Delta history.  Capture is
one PostgreSQL repeatable-read transaction; the follow-up export/restore step
will consume this contract without granting runtime owners database-admin
rights.
"""
from __future__ import annotations

import asyncio
from collections.abc import Mapping
import logging
import re
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.runtime_binding import RuntimeCheckpointSource


LOGGER = logging.getLogger(__name__)


class BackupClosureError(ValueError):
    """The proposed backup does not contain the identities needed to restore."""


class FrameworkBackupClosure(BaseModel):
    """Immutable identity inventory for one checkpoint recovery point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    session_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    checkpoint_schema: str = Field(pattern=r"^[a-z][a-z0-9_]*$")
    latest_checkpoint_id: str = Field(min_length=1)
    latest_checkpoint_namespace: str = ""
    latest_parent_checkpoint_id: str | None = None
    checkpoint_ids: tuple[str, ...] = Field(min_length=1)
    delta_checkpoint_ids: tuple[str, ...] = ()
    checkpoint_blob_keys: tuple[str, ...] = ()
    checkpoint_write_keys: tuple[str, ...] = ()
    application_identities: dict[str, tuple[str, ...]]

    @field_validator("checkpoint_ids", "delta_checkpoint_ids", "checkpoint_blob_keys", "checkpoint_write_keys")
    @classmethod
    def unique_values(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) != len(set(value)):
            raise ValueError("Backup closure contains duplicate identities")
        return value

    @model_validator(mode="after")
    def validate_identity(self):
        if self.latest_checkpoint_id not in self.checkpoint_ids:
            raise ValueError("Latest checkpoint is absent from the backup closure")
        if self.session_id not in self.application_identities.get("session", ()):
            raise ValueError("Backup closure does not include its Session identity")
        return self


def assert_backup_closure_complete(closure: FrameworkBackupClosure) -> None:
    """Reject a final-only checkpoint before any restore writer is invoked."""

    if closure.latest_parent_checkpoint_id is not None and closure.latest_parent_checkpoint_id not in closure.checkpoint_ids:
        raise BackupClosureError("checkpoint ancestor closure is incomplete")
    if set(closure.checkpoint_ids) != set(closure.delta_checkpoint_ids):
        raise BackupClosureError("Delta ancestor closure is incomplete")
    required = {"session", "task", "attempt"}
    missing = sorted(name for name in required if not closure.application_identities.get(name))
    if missing:
        raise BackupClosureError("application identity closure is incomplete: " + ",".join(missing))


def _table_name(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", value):
        raise BackupClosureError("Backup table name is not a safe identifier")
    return value


def _table_exists(cur, name: str) -> bool:
    cur.execute("SELECT to_regclass(%s) AS relation", ("public." + _table_name(name),))
    return cur.fetchone()["relation"] is not None


def _ids_for_session(cur, table: str, session_id: str) -> tuple[str, ...]:
    table = _table_name(table)
    cur.execute(sql.SQL("SELECT id FROM {} WHERE session_id=%s ORDER BY id").format(sql.Identifier(table)),
        (session_id,))
    return tuple(str(row["id"]) for row in cur.fetchall())


def _capture_sync(settings, source: RuntimeCheckpointSource, checkpoint_config: Mapping[str, Any]) -> FrameworkBackupClosure:
    source = RuntimeCheckpointSource.model_validate(source)
    configurable = dict((checkpoint_config or {}).get("configurable", {}))
    if configurable.get("thread_id") != source.binding.thread_id:
        raise BackupClosureError("Checkpoint thread does not match the runtime binding")
    logical_namespace = str(configurable.get("checkpoint_ns", ""))
    physical_namespace = source.binding.checkpoint_namespace + (
        "|" + logical_namespace if logical_namespace else ""
    )
    latest_id = str(configurable.get("checkpoint_id") or "")
    if not latest_id:
        raise BackupClosureError("A concrete checkpoint is required for a backup point")

    schema = _table_name(settings.deep_agents.checkpoint_schema)
    with postgres_connect(settings) as connection:
        with connection.cursor() as cur:
            cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
            try:
                session_table = _table_name(settings.database.postgres_session_table)
                cur.execute(sql.SQL("SELECT id FROM {} WHERE id=%s").format(sql.Identifier(session_table)),
                    (source.binding.session_id,))
                if cur.fetchone() is None:
                    raise BackupClosureError("Backup Session identity is missing")

                checkpoints = sql.Identifier(schema, "checkpoints")
                cur.execute(sql.SQL("SELECT checkpoint_id,parent_checkpoint_id,checkpoint FROM {} "
                    "WHERE thread_id=%s AND checkpoint_ns=%s").format(checkpoints),
                    (source.binding.thread_id, physical_namespace))
                rows = {str(row["checkpoint_id"]): row for row in cur.fetchall()}
                chain: list[str] = []
                current = latest_id
                while current:
                    row = rows.get(current)
                    if row is None:
                        raise BackupClosureError("checkpoint ancestor closure is incomplete")
                    if current in chain:
                        raise BackupClosureError("checkpoint ancestor chain contains a cycle")
                    chain.append(current)
                    current = str(row["parent_checkpoint_id"]) if row["parent_checkpoint_id"] else ""
                chain = list(reversed(chain))
                parent = rows[latest_id]["parent_checkpoint_id"]

                ids = list(chain)
                writes = sql.Identifier(schema, "checkpoint_writes")
                cur.execute(sql.SQL("SELECT checkpoint_id,task_id,idx,channel,task_path FROM {} "
                    "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=ANY(%s) "
                    "ORDER BY checkpoint_id,task_path,task_id,idx").format(writes),
                    (source.binding.thread_id, physical_namespace, ids))
                write_keys = tuple(
                    f"{row['checkpoint_id']}:{row['task_path']}:{row['task_id']}:{row['idx']}:{row['channel']}"
                    for row in cur.fetchall()
                )

                blob_versions: set[tuple[str, str]] = set()
                for checkpoint_id in chain:
                    values = rows[checkpoint_id]["checkpoint"] or {}
                    for channel, version in (values.get("channel_versions") or {}).items():
                        blob_versions.add((str(channel), str(version)))
                blobs = sql.Identifier(schema, "checkpoint_blobs")
                cur.execute(sql.SQL("SELECT channel,version FROM {} WHERE thread_id=%s AND checkpoint_ns=%s")
                    .format(blobs), (source.binding.thread_id, physical_namespace))
                blob_keys = tuple(sorted(
                    f"{channel}:{version}" for channel, version in (
                        (str(row["channel"]), str(row["version"])) for row in cur.fetchall()
                    ) if (channel, version) in blob_versions
                ))
                if blob_versions and len(blob_keys) != len(blob_versions):
                    observed = set(blob_keys)
                    missing = sorted(f"{channel}:{version}" for channel, version in blob_versions
                        if f"{channel}:{version}" not in observed)
                    raise BackupClosureError("checkpoint Delta blob closure is incomplete: " + ",".join(missing))

                database = settings.database
                identities: dict[str, tuple[str, ...]] = {
                    "session": (source.binding.session_id,),
                    "message": _ids_for_session(cur, database.postgres_message_table, source.binding.session_id),
                    "event": _ids_for_session(cur, database.postgres_event_table, source.binding.session_id),
                    "snapshot": _ids_for_session(cur, database.postgres_snapshot_table, source.binding.session_id),
                    "approval": _ids_for_session(cur, database.postgres_approval_table, source.binding.session_id),
                }
                task_table = _table_name(database.postgres_agent_task_table)
                cur.execute(sql.SQL("SELECT id FROM {} WHERE session_id=%s ORDER BY id").format(sql.Identifier(task_table)),
                    (source.binding.session_id,))
                identities["task"] = tuple(str(row["id"]) for row in cur.fetchall())
                attempt_table = _table_name(database.postgres_agent_attempt_table)
                cur.execute(sql.SQL("SELECT attempt.id FROM {} attempt JOIN {} task ON task.id=attempt.task_id "
                    "WHERE task.session_id=%s ORDER BY attempt.id").format(
                        sql.Identifier(attempt_table), sql.Identifier(task_table)), (source.binding.session_id,))
                identities["attempt"] = tuple(str(row["id"]) for row in cur.fetchall())
                optional = {
                    "tool_job": database.postgres_tool_job_table,
                    "tool_artifact": database.postgres_tool_artifact_table,
                }
                for label, table in optional.items():
                    identities[label] = _ids_for_session(cur, table, source.binding.session_id) if _table_exists(cur, table) else ()

                links = f"{task_table}_interrupt"
                if _table_exists(cur, links):
                    cur.execute(sql.SQL("SELECT link.approval_id FROM {} link JOIN {} approval "
                        "ON approval.id=link.approval_id WHERE approval.session_id=%s ORDER BY link.approval_id").format(
                            sql.Identifier(links), sql.Identifier(database.postgres_approval_table)),
                        (source.binding.session_id,))
                    identities["approval_link"] = tuple(str(row["approval_id"]) for row in cur.fetchall())
                else:
                    identities["approval_link"] = ()
                decisions = f"{task_table}_decision"
                if _table_exists(cur, decisions):
                    cur.execute(sql.SQL("SELECT decision.decision_id FROM {} decision JOIN {} link "
                        "ON link.approval_id=decision.approval_id JOIN {} approval ON approval.id=link.approval_id "
                        "WHERE approval.session_id=%s ORDER BY decision.decision_id").format(
                            sql.Identifier(decisions), sql.Identifier(links), sql.Identifier(database.postgres_approval_table)),
                        (source.binding.session_id,))
                    identities["decision"] = tuple(str(row["decision_id"]) for row in cur.fetchall())
                else:
                    identities["decision"] = ()
                closure = FrameworkBackupClosure(
                    binding_fingerprint=source.binding.fingerprint,
                    session_id=source.binding.session_id,
                    thread_id=source.binding.thread_id,
                    checkpoint_schema=schema,
                    latest_checkpoint_id=latest_id,
                    latest_checkpoint_namespace=physical_namespace,
                    latest_parent_checkpoint_id=str(parent) if parent else None,
                    checkpoint_ids=tuple(chain),
                    delta_checkpoint_ids=tuple(chain),
                    checkpoint_blob_keys=blob_keys,
                    checkpoint_write_keys=write_keys,
                    application_identities=identities,
                )
                assert_backup_closure_complete(closure)
                LOGGER.info("framework_backup_closure_captured", extra={
                    "session_id": closure.session_id,
                    "thread_id": closure.thread_id,
                    "latest_checkpoint_id": closure.latest_checkpoint_id,
                    "checkpoint_count": len(closure.checkpoint_ids),
                    "delta_write_count": len(closure.checkpoint_write_keys),
                    "application_identity_counts": {
                        name: len(values) for name, values in closure.application_identities.items()
                    },
                })
                connection.commit()
                return closure
            except Exception:
                connection.rollback()
                raise


async def capture_backup_closure(settings, *, source: RuntimeCheckpointSource, checkpoint_config: Mapping[str, Any]) -> FrameworkBackupClosure:
    """Capture one read-only application/checkpoint/Delta identity closure."""

    return await asyncio.to_thread(_capture_sync, settings, source, checkpoint_config)
