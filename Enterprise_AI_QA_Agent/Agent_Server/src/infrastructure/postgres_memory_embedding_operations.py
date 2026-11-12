"""Backfill operation facts share Memory row locks, not a task or retry scheduler.

No upstream counterpart (checked: Turn Memory embedding receipts, CaseOperations,
EmbeddingJobStore, v4 §10.1): standalone maintenance has no framework owner/stage.
Keep its provider evidence independently of mutable Memory metadata.
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from uuid import uuid4

from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_parts, postgres_relation_sql
from src.infrastructure.storage_utils import ensure_utc_datetime, make_json_safe
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory import MEMORY_EMBEDDING_OPERATION_ID_KEY
from src.schemas.memory_embedding_backfill import (
    MemoryEmbeddingBackfillOperation, MemoryEmbeddingBackfillWork, MemoryEmbeddingBackfillReconciliation,
    backfill_input_sha256, backfill_operation_id,
)


class MemoryBackfillSourceChanged(RuntimeError):
    pass


class PostgresMemoryEmbeddingOperations:
    def __init__(self, settings):
        relation = settings.database.postgres_memory_table
        self.memory = postgres_relation_sql(postgres_relation_parts(relation))
        self.table = derived_postgres_table(relation, "emb_ops")

    def exists(self, cur) -> bool:
        cur.execute("SELECT to_regclass(%s) AS relation", (self.table,))
        return cur.fetchone()["relation"] is not None

    def initialize(self, cur):
        if self.exists(cur):
            return
        # Same short transaction-scoped initialization lock as the existing
        # plan_projection lock; no provider I/O occurs under this lock.
        cur.execute("SELECT %s::regclass::oid AS table_oid", (self.memory,))
        digest = approval_value_hash({"resource": "memory_embedding_operations_init_v1",
            "table_oid": int(cur.fetchone()["table_oid"])})
        key = int(digest[:16], 16)
        if key >= 1 << 63:
            key -= 1 << 64
        cur.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s::bigint)", (key,))
        if self.exists(cur):
            return
        cur.execute(f"""CREATE TABLE IF NOT EXISTS {self.table} (
            operation_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL,
            source_updated_at TIMESTAMPTZ NOT NULL, record JSONB NOT NULL,
            UNIQUE(memory_id, source_updated_at))""")

    def blocked(self, cur, *, alias="memory") -> str:
        # Before the first maintenance invocation, no new-protocol ledger exists.
        # This catalog check never classifies an existing invoking call as absent.
        if not self.exists(cur):
            return "FALSE"
        return f"""EXISTS (SELECT 1 FROM {self.table} operation
            WHERE operation.memory_id={alias}.id AND operation.source_updated_at={alias}.updated_at
            AND operation.record->>'status' IN ('invoking','unknown','unavailable'))"""

    def read(self, cur, operation_id, *, lock=False):
        cur.execute(f"SELECT operation_id,memory_id,source_updated_at,record FROM {self.table} WHERE operation_id=%s" + (" FOR UPDATE" if lock else ""),
            (operation_id,))
        row = cur.fetchone()
        if row is None:
            return None
        operation = MemoryEmbeddingBackfillOperation.model_validate_json(json.dumps(row["record"]))
        if ((row["operation_id"], row["memory_id"], ensure_utc_datetime(row["source_updated_at"]))
            != (operation.operation_id, operation.memory_id, ensure_utc_datetime(operation.source_updated_at))):
            raise ValueError("Backfill operation index differs from its recorded source identity")
        return operation

    def reconcile(self, cur, operation_id):
        # Same first-statement snapshot contract as FrameworkMessageDiagnostics.
        # Catalog absence is an observation, never evidence that old I/O did not occur.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT transaction_timestamp() AS observed_at, pg_current_snapshot()::text AS snapshot_id")
        observation = cur.fetchone()
        original = self.read(cur, operation_id) if self.exists(cur) else None
        if original is None:
            return MemoryEmbeddingBackfillReconciliation(**observation, operation_id=operation_id,
                status="not_recorded", reason_code="operation_not_recorded")
        cur.execute(f"SELECT *,embedding::text AS embedding FROM {self.memory} WHERE id=%s", (original.memory_id,))
        row = cur.fetchone()
        if row is None:
            status, reason = "drifted", "source_missing"
        elif original.applied_at is not None:
            verified = self.row_hash(row) == original.applied_row_sha256
            status, reason = ("applied", "applied_row_verified") if verified else ("drifted", "applied_row_drifted")
        elif row["embedding"] is not None:
            status, reason = "drifted", "source_embedded_without_application_receipt"
        elif not self._same_source(row, original):
            status, reason = "drifted", "source_changed"
        else:
            status, reason = {
                "invoking": ("unknown", "provider_effect_unknown"),
                "unknown": ("unknown", "provider_effect_unknown"),
                "unavailable": ("unavailable", "embedding_configuration_unavailable"),
                "completed": ("response_saved", "provider_response_recorded"),
            }[original.status]
        return MemoryEmbeddingBackfillReconciliation(**observation, operation_id=original.operation_id,
            memory_id=original.memory_id, source_updated_at=original.source_updated_at,
            operation_status=original.status, status=status, reason_code=reason,
            response_recorded=original.response is not None)

    @staticmethod
    def _same_source(row, operation):
        point = SimpleNamespace(summary=row["summary"], content=row["content"])
        return (ensure_utc_datetime(row["updated_at"]) == ensure_utc_datetime(operation.source_updated_at)
            and backfill_input_sha256(point) == operation.request_sha256
            and MEMORY_EMBEDDING_OPERATION_ID_KEY not in (row["metadata"] or {}))

    def prepare(self, cur, points):
        if not points:
            return []
        if len({point.id for point in points}) != len(points):
            raise ValueError("Backfill batch contains duplicate Memory identities")
        self.initialize(cur)
        cur.execute(f"SELECT * FROM {self.memory} WHERE id=ANY(%s) ORDER BY id FOR UPDATE",
            ([point.id for point in points],))
        rows = {row["id"]: row for row in cur.fetchall()}
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        work = []
        for point in points:
            row = rows.get(point.id)
            if row is not None and (row["embedding"] is not None
                or MEMORY_EMBEDDING_OPERATION_ID_KEY in (row["metadata"] or {})):
                continue
            operation = MemoryEmbeddingBackfillOperation(
                operation_id=backfill_operation_id(point.id, point.updated_at), memory_id=point.id,
                source_updated_at=point.updated_at, request_sha256=backfill_input_sha256(point),
                invocation_id=str(uuid4()), status="invoking", started_at=now,
            )
            if row is None or not self._same_source(row, operation):
                raise MemoryBackfillSourceChanged(f"Backfill source changed before invocation: {point.id}")
            original = self.read(cur, operation.operation_id, lock=True)
            if original is not None:
                if original.request_sha256 != operation.request_sha256:
                    raise MemoryBackfillSourceChanged(f"Backfill request differs from its original operation: {point.id}")
                work.append(MemoryEmbeddingBackfillWork(original, False))
                continue
            cur.execute(f"INSERT INTO {self.table}(operation_id,memory_id,source_updated_at,record) VALUES(%s,%s,%s,%s::jsonb)",
                (operation.operation_id, operation.memory_id, operation.source_updated_at, operation.model_dump_json()))
            work.append(MemoryEmbeddingBackfillWork(operation, True))
        return work

    def record_outcomes(self, cur, operations):
        for operation in sorted(operations, key=lambda value: value.operation_id):
            operation = MemoryEmbeddingBackfillOperation.model_validate_json(operation.model_dump_json())
            original = self.read(cur, operation.operation_id, lock=True)
            if original == operation:
                continue
            expected = operation.model_copy(update={"status": "invoking", "completed_at": None,
                "response": None, "error_type": None, "applied_at": None, "applied_row_sha256": None})
            if original is None or original != expected or operation.status == "invoking" or operation.applied_at is not None:
                raise RuntimeError(f"Backfill outcome differs from its invoking original: {operation.operation_id}")
            cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE operation_id=%s",
                (operation.model_dump_json(), operation.operation_id))

    def require_apply(self, cur, operations):
        if len({operation.memory_id for operation in operations}) != len(operations):
            raise ValueError("Backfill application contains duplicate Memory identities")
        cur.execute(f"SELECT *,embedding::text AS embedding FROM {self.memory} WHERE id=ANY(%s) ORDER BY id FOR UPDATE",
            ([operation.memory_id for operation in operations],))
        rows = {row["id"]: row for row in cur.fetchall()}
        pending = []
        for expected in sorted(operations, key=lambda value: value.operation_id):
            original = self.read(cur, expected.operation_id, lock=True)
            if (original is None or original.status != "completed"
                or original.model_copy(update={"applied_at": None, "applied_row_sha256": None})
                    != expected.model_copy(update={"applied_at": None, "applied_row_sha256": None})):
                raise RuntimeError(f"Backfill application has no matching response: {expected.operation_id}")
            row = rows.get(original.memory_id)
            if original.applied_at is not None:
                if row is None or self.row_hash(row) != original.applied_row_sha256:
                    raise MemoryBackfillSourceChanged(f"Applied backfill row changed: {original.memory_id}")
                continue
            if row is None or row["embedding"] is not None or not self._same_source(row, original):
                raise MemoryBackfillSourceChanged(f"Backfill source changed before application: {original.memory_id}")
            pending.append(original)
        return pending

    @staticmethod
    def row_hash(row):
        return approval_value_hash(make_json_safe(dict(row)))

    def record_applied(self, cur, operations):
        for operation in operations:
            cur.execute(f"SELECT *,embedding::text AS embedding FROM {self.memory} WHERE id=%s", (operation.memory_id,))
            row = cur.fetchone()
            if row is None or row["embedding"] is None:
                raise RuntimeError(f"Backfill response has no applied Memory row: {operation.memory_id}")
            cur.execute("SELECT clock_timestamp() AS now")
            applied = operation.model_copy(update={"applied_at": cur.fetchone()["now"], "applied_row_sha256": self.row_hash(row)})
            cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE operation_id=%s",
                (applied.model_dump_json(), operation.operation_id))
