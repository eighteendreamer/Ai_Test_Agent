"""Durable state for low-priority Embedding tasks."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import uuid4

from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_embedding_operation import (
    CASE_EMBEDDING_SOURCE_FIELDS, CaseEmbeddingOperation, CaseEmbeddingRequest, case_embedding_operation_id,
)
from src.schemas.framework_approval import approval_value_hash
from src.schemas.case_embedding_application import CaseEmbeddingApplication
from src.schemas.case_embedding_replica import CaseEmbeddingReplicaReceipt, case_replica_metadata


TERMINAL_STATUSES = frozenset({"completed", "superseded"})
PROGRESS_STATUSES = frozenset({"embedding", "persisted", "replicating"})
RECOVERY_REQUIRED = "recovery_required"
PROGRESS_PREDECESSORS = {"embedding": "claimed", "persisted": "embedding", "replicating": "persisted"}
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class EmbeddingJob:
    task_id: str
    source_type: str
    source_id: str
    source_version: str
    project_id: str
    case_id: str
    case_version_id: str
    content_hash: str
    status: str
    embedding_version: str | None
    embedding_dimension: int | None
    redis_key: str | None
    attempts: int
    worker_id: str | None
    lease_expires_at: datetime | None
    last_error_type: str | None
    created_at: datetime | None
    updated_at: datetime | None
    completed_at: datetime | None
    recovery_phase: str | None = None
    execution_protocol_version: int | None = None
    provider_operation: CaseEmbeddingOperation | None = None
    vector_application: CaseEmbeddingApplication | None = None
    vector_replica: CaseEmbeddingReplicaReceipt | None = None


class PostgresEmbeddingJobStore:
    def __init__(self, settings: Settings, *, lease_seconds: int = 900) -> None:
        self._settings = settings
        self._lease_seconds = max(1, int(lease_seconds))
        self._table = settings.database.postgres_embedding_job_table

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    async def enqueue(
        self,
        *,
        payload: dict[str, Any],
        stream: str,
        outbox_table: str,
    ) -> bool:
        return await asyncio.to_thread(
            self._enqueue_sync,
            payload,
            stream,
            outbox_table,
        )

    async def begin(self, task_id: str, *, worker_id: str) -> EmbeddingJob | None:
        return await asyncio.to_thread(self._begin_sync, task_id, worker_id)

    async def progress(
        self,
        task_id: str,
        *,
        worker_id: str,
        expected_attempt: int,
        status: str,
        embedding_version: str | None,
        embedding_dimension: int | None,
    ) -> bool:
        if status not in PROGRESS_STATUSES:
            raise ValueError(f"Unsupported embedding progress status: {status}")
        return await asyncio.to_thread(
            self._progress_sync,
            task_id,
            worker_id,
            expected_attempt,
            status,
            embedding_version,
            embedding_dimension,
        )

    async def complete(
        self,
        task_id: str,
        *,
        worker_id: str,
        expected_attempt: int,
        status: str,
        embedding_version: str | None,
        embedding_dimension: int | None,
        redis_key: str | None,
    ) -> bool:
        if status not in TERMINAL_STATUSES:
            raise ValueError(f"Unsupported embedding terminal status: {status}")
        return await asyncio.to_thread(
            self._complete_sync,
            task_id,
            worker_id,
            expected_attempt,
            status,
            embedding_version,
            embedding_dimension,
            redis_key,
        )

    async def fail(self, task_id: str, *, worker_id: str, expected_attempt: int, error_type: str) -> bool:
        return await asyncio.to_thread(
            self._fail_sync,
            task_id,
            worker_id,
            expected_attempt,
            error_type,
        )

    async def get(self, task_id: str) -> EmbeddingJob | None:
        return await asyncio.to_thread(self._get_sync, task_id)

    async def prepare_provider_operation(self, claim: EmbeddingJob, request: CaseEmbeddingRequest) -> CaseEmbeddingOperation:
        return await asyncio.to_thread(self._prepare_provider_operation_sync, claim, request)

    async def record_provider_outcome(self, operation: CaseEmbeddingOperation) -> None:
        await asyncio.to_thread(self._record_provider_outcome_sync, operation)

    def _prepare_provider_operation_sync(self, claim, request):
        request = CaseEmbeddingRequest.model_validate_json(request.model_dump_json())
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            row = self._lock_job(cur, claim.task_id)
            cur.execute("SELECT clock_timestamp() AS now")
            now = cur.fetchone()["now"]
            if (row is None or row["status"] != "claimed" or row["attempts"] != claim.attempts
                or row["worker_id"] != claim.worker_id or row["execution_protocol_version"] != 1
                or row["lease_expires_at"] is None or row["lease_expires_at"] <= now
                or tuple(row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS) != tuple(getattr(claim, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)):
                raise RuntimeError("Case embedding invocation has no current original claim")
            if row.get("provider_operation") is not None:
                self._operation(row)
                raise RuntimeError("Case embedding invocation already has provider evidence; reconcile without replay")
            operation = CaseEmbeddingOperation(**{key: row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS},
                schema_version=1, scope="case_embedding_provider_only",
                operation_id=case_embedding_operation_id(claim.task_id), request=request,
                request_sha256=approval_value_hash(request.model_dump(mode="json")), invocation_id=str(uuid4()),
                execution_attempt=claim.attempts, worker_id=claim.worker_id, started_at=now, status="invoking")
            cur.execute(f"""UPDATE {self._table} SET status='embedding', provider_operation=%s::jsonb,
                lease_expires_at=clock_timestamp()+%s*interval '1 second', updated_at=clock_timestamp()
                WHERE task_id=%s AND lease_expires_at>clock_timestamp()""",
                (operation.model_dump_json(), self._lease_seconds, claim.task_id))
            if cur.rowcount != 1:
                raise RuntimeError("Case embedding invocation claim expired during preparation")
        LOGGER.info("case_embedding_provider_prepared", extra={"task_id": claim.task_id,
            "operation_id": operation.operation_id, "execution_attempt": claim.attempts, "status": "invoking"})
        return operation

    def _record_provider_outcome_sync(self, operation):
        operation = CaseEmbeddingOperation.model_validate_json(operation.model_dump_json())
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            row = self._lock_job(cur, operation.task_id)
            original = self._operation(row) if row is not None else None
            if original == operation:
                return
            expected = operation.model_copy(update={"status": "invoking", "completed_at": None,
                "response": None, "error_type": None})
            if original is None or original != expected or operation.status == "invoking":
                raise RuntimeError("Case embedding outcome differs from its invoking original")
            # An original late response is evidence only. Never renew or change
            # the job phase, execution owner, attempts or authoritative result.
            cur.execute(f"UPDATE {self._table} SET provider_operation=%s::jsonb WHERE task_id=%s",
                (operation.model_dump_json(), operation.task_id))
        LOGGER.info("case_embedding_provider_outcome_saved", extra={"task_id": operation.task_id,
            "operation_id": operation.operation_id, "execution_attempt": operation.execution_attempt,
            "status": operation.status, "automatic_replay": False})

    @staticmethod
    def _operation(row):
        if row.get("provider_operation") is None:
            return None
        try:
            operation = CaseEmbeddingOperation.model_validate_json(json.dumps(row["provider_operation"]))
            if operation.source_identity() != tuple(row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS):
                raise ValueError("source identity differs")
            return operation
        except (ValueError, TypeError):
            raise ValueError("Case embedding provider evidence is invalid or differs from its job") from None

    def _initialize_sync(self) -> None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._table} (
                        task_id TEXT PRIMARY KEY,
                        source_type TEXT NOT NULL,
                        source_id TEXT NOT NULL,
                        source_version TEXT NOT NULL,
                        project_id TEXT NOT NULL,
                        case_id TEXT NOT NULL,
                        case_version_id TEXT NOT NULL,
                        content_hash TEXT NOT NULL,
                        status TEXT NOT NULL,
                        embedding_version TEXT NULL,
                        embedding_dimension INTEGER NULL,
                        redis_key TEXT NULL,
                        attempts INTEGER NOT NULL DEFAULT 0,
                        worker_id TEXT NULL,
                        lease_expires_at TIMESTAMPTZ NULL,
                        last_error_type TEXT NULL,
                        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        completed_at TIMESTAMPTZ NULL,
                        recovery_phase TEXT NULL,
                        execution_protocol_version INTEGER NULL,
                        provider_operation JSONB NULL,
                        vector_application JSONB NULL,
                        vector_replica JSONB NULL
                    )
                    """
                )
                cur.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS recovery_phase TEXT NULL")
                cur.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS execution_protocol_version INTEGER NULL")
                cur.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS provider_operation JSONB NULL")
                cur.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS vector_application JSONB NULL")
                cur.execute(f"ALTER TABLE {self._table} ADD COLUMN IF NOT EXISTS vector_replica JSONB NULL")
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {self._table}_status_idx "
                    f"ON {self._table} (status, updated_at DESC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {self._table}_source_idx "
                    f"ON {self._table} (source_type, source_id, created_at DESC)"
                )

    def _enqueue_sync(
        self,
        payload: dict[str, Any],
        stream: str,
        outbox_table: str,
    ) -> bool:
        task_id = str(payload["task_id"])
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                inserted = self.insert_job(cur, payload, table_name=self._table)
                cur.execute(
                    f"""
                    INSERT INTO {outbox_table} (event_key, stream, payload)
                    VALUES (%s, %s, %s::jsonb)
                    ON CONFLICT (event_key) DO NOTHING
                    """,
                    (
                        f"embedding:{task_id}",
                        stream,
                        json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    ),
                )
                outbox_inserted = cur.rowcount == 1
                if inserted != outbox_inserted:
                    raise RuntimeError(
                        "Embedding job and Outbox idempotency state diverged"
                    )
        return inserted

    @staticmethod
    def insert_job(cur, payload: dict[str, Any], *, table_name: str) -> bool:
        cur.execute(
            f"""
            INSERT INTO {table_name} (
                task_id, source_type, source_id, source_version, project_id,
                case_id, case_version_id, content_hash, status
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'queued')
            ON CONFLICT (task_id) DO NOTHING
            """,
            (
                payload["task_id"],
                payload["source_type"],
                payload["source_id"],
                payload["source_version"],
                payload["project_id"],
                payload["case_id"],
                payload["case_version_id"],
                payload["content_hash"],
            ),
        )
        return cur.rowcount == 1

    def _begin_sync(self, task_id: str, worker_id: str) -> EmbeddingJob | None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                # The existing phase distinguishes pre-send reclaim from unknown I/O.
                row = self._lock_job(cur, task_id)
                if row is None or row["status"] in TERMINAL_STATUSES | {RECOVERY_REQUIRED}:
                    return None
                if (row["status"] not in {"queued", "retryable", "claimed", "failed"} | PROGRESS_STATUSES
                    or row.get("execution_protocol_version") not in (None, 1)):
                    raise ValueError("Embedding job execution format is not supported")
                cur.execute("SELECT clock_timestamp() AS now")
                observed_at = cur.fetchone()["now"]
                if row["lease_expires_at"] is not None and row["lease_expires_at"] > observed_at:
                    return None
                safe_to_start = {"queued": row["attempts"] == 0,
                    "retryable": row.get("execution_protocol_version") == 1,
                    "claimed": row.get("execution_protocol_version") == 1}.get(row["status"], False)
                if not safe_to_start:
                    cur.execute(f"""UPDATE {self._table} SET status=%s, recovery_phase=status,
                        worker_id=NULL, lease_expires_at=NULL, updated_at=clock_timestamp()
                        WHERE task_id=%s""", (RECOVERY_REQUIRED, task_id))
                    LOGGER.warning("embedding_job_recovery_required", extra={"task_id": task_id,
                        "previous_status": row["status"], "execution_attempt": row["attempts"],
                        "automatic_replay": False})
                    return None
                cur.execute(
                    f"""
                    UPDATE {self._table}
                    SET status = 'claimed', attempts = attempts + 1,
                        worker_id = %s,
                        execution_protocol_version = 1,
                        lease_expires_at = clock_timestamp() + %s * INTERVAL '1 second',
                        last_error_type = NULL, recovery_phase=NULL, updated_at = clock_timestamp()
                    WHERE task_id = %s
                    RETURNING *
                    """,
                    (worker_id, self._lease_seconds, task_id),
                )
                return self._from_row(cur.fetchone())

    def _progress_sync(
        self,
        task_id: str,
        worker_id: str,
        expected_attempt: int,
        status: str,
        embedding_version: str | None,
        embedding_dimension: int | None,
    ) -> bool:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                self._lock_job(cur, task_id)
                cur.execute(
                    f"""
                    UPDATE {self._table}
                    SET status = %s,
                        embedding_version = COALESCE(%s, embedding_version),
                        embedding_dimension = COALESCE(%s, embedding_dimension),
                        lease_expires_at = clock_timestamp() + %s * INTERVAL '1 second',
                        updated_at = clock_timestamp()
                    WHERE task_id = %s AND worker_id = %s
                      AND attempts = %s AND status = %s
                      AND execution_protocol_version = 1
                      AND lease_expires_at > clock_timestamp()
                    """,
                    (
                        status,
                        embedding_version,
                        embedding_dimension,
                        self._lease_seconds,
                        task_id,
                        worker_id,
                        expected_attempt,
                        PROGRESS_PREDECESSORS[status],
                    ),
                )
                return cur.rowcount == 1

    def _complete_sync(
        self,
        task_id: str,
        worker_id: str,
        expected_attempt: int,
        status: str,
        embedding_version: str | None,
        embedding_dimension: int | None,
        redis_key: str | None,
    ) -> bool:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                self._lock_job(cur, task_id)
                cur.execute(
                    f"""
                    UPDATE {self._table}
                    SET status = %s, embedding_version = %s,
                        embedding_dimension = %s, redis_key = %s,
                        worker_id = NULL, lease_expires_at = NULL,
                        last_error_type = NULL, completed_at = clock_timestamp(), updated_at = clock_timestamp()
                    WHERE task_id = %s AND worker_id = %s
                      AND attempts = %s AND status = ANY(%s)
                      AND execution_protocol_version = 1
                      AND lease_expires_at > clock_timestamp()
                    """,
                    (
                        status,
                        embedding_version,
                        embedding_dimension,
                        redis_key,
                        task_id,
                        worker_id,
                        expected_attempt,
                        ["persisted", "replicating"] if status == "completed" else ["claimed"],
                    ),
                )
                return cur.rowcount == 1

    def _fail_sync(self, task_id: str, worker_id: str, expected_attempt: int, error_type: str) -> bool:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                self._lock_job(cur, task_id)
                cur.execute(
                    f"""
                    UPDATE {self._table}
                    SET status = CASE WHEN status='claimed' THEN 'retryable' ELSE 'recovery_required' END,
                        recovery_phase = CASE WHEN status='claimed' THEN NULL ELSE status END,
                        last_error_type = %s,
                        worker_id = NULL, lease_expires_at = NULL, updated_at = clock_timestamp()
                    WHERE task_id = %s AND worker_id = %s
                      AND attempts = %s AND lease_expires_at > clock_timestamp()
                      AND execution_protocol_version = 1
                      AND status IN ('claimed', 'embedding', 'persisted', 'replicating')
                    """,
                    (str(error_type)[:200], task_id, worker_id, expected_attempt),
                )
                return cur.rowcount == 1

    def _lock_job(self, cur, task_id):
        return self._read_job(cur, task_id, lock=True)

    def _read_job(self, cur, task_id, *, lock=False):
        cur.execute(f"SELECT * FROM {self._table} WHERE task_id=%s" + (" FOR UPDATE" if lock else ""), (task_id,))
        return cur.fetchone()

    def _get_sync(self, task_id: str) -> EmbeddingJob | None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                row = self._read_job(cur, task_id)
        if not row:
            return None
        return self._from_row(row)

    @staticmethod
    def _from_row(row) -> EmbeddingJob:
        operation = PostgresEmbeddingJobStore._operation(row)
        application = PostgresEmbeddingJobStore._application(row, operation)
        return EmbeddingJob(
            task_id=str(row["task_id"]),
            source_type=str(row["source_type"]),
            source_id=str(row["source_id"]),
            source_version=str(row["source_version"]),
            project_id=str(row["project_id"]),
            case_id=str(row["case_id"]),
            case_version_id=str(row["case_version_id"]),
            content_hash=str(row["content_hash"]),
            status=str(row["status"]),
            embedding_version=row.get("embedding_version"),
            embedding_dimension=(
                int(row["embedding_dimension"])
                if row.get("embedding_dimension") is not None
                else None
            ),
            redis_key=row.get("redis_key"),
            attempts=int(row.get("attempts") or 0),
            worker_id=row.get("worker_id"),
            lease_expires_at=row.get("lease_expires_at"),
            last_error_type=row.get("last_error_type"),
            created_at=row.get("created_at"),
            updated_at=row.get("updated_at"),
            completed_at=row.get("completed_at"),
            recovery_phase=row.get("recovery_phase"),
            execution_protocol_version=row.get("execution_protocol_version"),
            provider_operation=operation,
            vector_application=application,
            vector_replica=PostgresEmbeddingJobStore._replica(row, application),
        )

    @staticmethod
    def _replica(row, application):
        if row.get("vector_replica") is None:
            return None
        try:
            receipt = CaseEmbeddingReplicaReceipt.model_validate(row["vector_replica"])
            operation = PostgresEmbeddingJobStore._operation(row)
            if (application is None or receipt.task_id != row["task_id"]
                or receipt.operation_id != application.operation_id or receipt.row_sha256 != application.row_sha256
                or receipt.application_sha256 != approval_value_hash(application.model_dump(mode="json"))):
                raise ValueError("Replica differs from its original applied source")
            if receipt.embedding_version != operation.response.embedding_version:
                raise ValueError("Replica differs from its original embedding version")
            receipt.target.require_content(operation.response.vectors[0], case_replica_metadata(operation))
            return receipt
        except (ValueError, TypeError):
            raise ValueError("Case embedding replica evidence is invalid or differs from its original") from None

    @staticmethod
    def _application(row, operation):
        if row.get("vector_application") is None:
            return None
        try:
            proof = CaseEmbeddingApplication.model_validate_json(json.dumps(row["vector_application"]))
            if (operation is None or operation.status != "completed" or proof.operation_id != operation.operation_id
                or proof.operation_sha256 != approval_value_hash(operation.model_dump(mode="json"))):
                raise ValueError("Application differs from its original provider evidence")
            return proof
        except (ValueError, TypeError):
            raise ValueError("Case embedding application evidence is invalid or differs from its original") from None
