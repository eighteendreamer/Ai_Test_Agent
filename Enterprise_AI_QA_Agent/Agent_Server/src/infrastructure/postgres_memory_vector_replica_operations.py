"""PostgreSQL journal for one Memory row's derived Redis vector target."""
from __future__ import annotations

import json
import logging

from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_parts, postgres_relation_sql
from src.infrastructure.postgres_memory_evidence import evidence_table_exists, initialize_memory_evidence
from src.infrastructure.storage_utils import ensure_utc_datetime
from src.schemas.memory import MemoryVectorRecord
from src.schemas.memory_vector_replica import (
    MemoryVectorReplicaIntent, MemoryVectorReplicaReceipt, MemoryVectorReplicaReconciliation,
    MemoryVectorReplicaDiagnosticSnapshot, memory_vector_source_sha256, memory_vector_replica_metadata,
)
from src.schemas.framework_approval import approval_value_hash

LOGGER = logging.getLogger(__name__)


class MemoryVectorReplicaSourceChanged(RuntimeError):
    pass


class PostgresMemoryVectorReplicaOperations:
    def __init__(self, settings):
        relation = settings.database.postgres_memory_table
        self.memory = postgres_relation_sql(postgres_relation_parts(relation))
        self.table = derived_postgres_table(relation, "vec_replicas")

    def exists(self, cur):
        cur.execute("SELECT to_regclass(%s) AS relation", (self.table,))
        return cur.fetchone()["relation"] is not None

    def initialize(self, cur):
        initialize_memory_evidence(cur, memory=self.memory, table=self.table,
            resource="memory_vector_replica_operations_init_v1", definition="""
            replica_operation_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL,
            source_updated_at TIMESTAMPTZ NOT NULL, redis_sha256 TEXT NOT NULL,
            record JSONB NOT NULL""")

    def read(self, cur, operation_id, *, lock=False):
        if not self.exists(cur):
            return None
        cur.execute(f"SELECT replica_operation_id,memory_id,source_updated_at,redis_sha256,record "
            f"FROM {self.table} WHERE replica_operation_id=%s" + (" FOR UPDATE" if lock else ""),
            (operation_id,))
        row = cur.fetchone()
        if row is None:
            return None
        receipt = MemoryVectorReplicaReceipt.model_validate_json(json.dumps(row["record"]))
        if (row["replica_operation_id"], row["memory_id"], ensure_utc_datetime(row["source_updated_at"]),
            row["redis_sha256"]) != (receipt.replica_operation_id, receipt.memory_id,
                ensure_utc_datetime(receipt.source_updated_at), receipt.target.redis_sha256):
            raise ValueError("Memory replica receipt index differs from its immutable record")
        return receipt

    def read_source(self, cur, memory_id, *, lock=False):
        cur.execute(f"SELECT id,embedding::text AS embedding,stale,metadata,updated_at FROM {self.memory} "
            "WHERE id=%s" + (" FOR UPDATE" if lock else ""), (memory_id,))
        row = cur.fetchone()
        if row is None or row["embedding"] is None:
            return None
        embedding = json.loads(row["embedding"])
        if not isinstance(embedding, list) or not embedding:
            raise ValueError("Stored Memory vector is not a non-empty list")
        return MemoryVectorRecord(id=row["id"], embedding=[float(value) for value in embedding],
            stale=bool(row["stale"]), metadata=row["metadata"] or {},
            updated_at=ensure_utc_datetime(row["updated_at"]))

    def reconcile(self, cur, operation_id):
        return self.diagnostic_snapshot(cur, operation_id).observation

    def diagnostic_snapshot(self, cur, operation_id):
        # Reuse the maintenance/page diagnostic snapshot contract; never initialize
        # missing stores or turn a historical confirmation into a live target check.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT transaction_timestamp() AS observed_at, pg_current_snapshot()::text AS snapshot_id")
        observation = cur.fetchone()
        receipt_present = self.exists(cur)
        source_present = evidence_table_exists(cur, self.memory)
        original = self.read(cur, operation_id) if receipt_present else None
        source = None

        def result(**values):
            return MemoryVectorReplicaDiagnosticSnapshot(MemoryVectorReplicaReconciliation(**values), original, source)

        values = dict(**observation, replica_operation_id=operation_id,
            receipt_store_present=receipt_present, source_store_present=source_present)
        if original is None:
            return result(**values, status="not_recorded",
                reason_code="receipt_not_recorded" if receipt_present else "receipt_store_missing")
        values.update(receipt_recorded=True, memory_id=original.memory_id,
            source_updated_at=original.source_updated_at, embedding_version=original.embedding_version,
            receipt_status=original.status, historical_verified=original.status == "verified",
            verified_at=original.verified_at)
        source = self.read_source(cur, original.memory_id) if source_present else None
        if not source_present:
            return result(**values, status="drifted", reason_code="source_store_missing")
        if source is None:
            cur.execute(f"SELECT 1 FROM {self.memory} WHERE id=%s", (original.memory_id,))
            row_present = cur.fetchone() is not None
            return result(**values, source_row_present=row_present, status="drifted",
                reason_code="source_unembedded" if row_present else "source_missing")
        values["source_row_present"] = True
        if ensure_utc_datetime(source.updated_at) != ensure_utc_datetime(original.source_updated_at):
            return result(**values, status="drifted", reason_code="source_changed")
        if (memory_vector_source_sha256(source) != original.source_sha256
            or str(source.metadata.get("embedding_version") or "") != original.embedding_version):
            return result(**values, status="drifted", reason_code="source_proof_mismatch")
        values["source_matches"] = True
        try:
            original.target.require_content(source.embedding, memory_vector_replica_metadata(source))
        except ValueError:
            return result(**values, status="drifted", reason_code="target_proof_mismatch")
        return result(**values,
            status="receipt_verified" if original.status == "verified" else "unknown",
            reason_code="receipt_source_verified" if original.status == "verified" else "intent_unconfirmed")

    def observe(self, cur, source, target, *, verified, expected_receipt=None):
        if expected_receipt is None:
            self.initialize(cur)
        elif not self.exists(cur):
            raise RuntimeError("Memory replica repair has no original receipt store")
        current_source = self.read_source(cur, source.id, lock=True)
        if current_source != source:
            raise MemoryVectorReplicaSourceChanged("Memory replica source changed before receipt observation")
        intent = MemoryVectorReplicaIntent.from_source(source, target)
        operation_id = approval_value_hash(intent.model_dump(mode="json"))
        original = self.read(cur, operation_id, lock=True)
        if expected_receipt is not None and (original is None
            or not original.is_same_or_confirmation_of(expected_receipt)):
            raise RuntimeError("Memory replica receipt changed before original-target repair")
        confirmation_reused = expected_receipt is not None and original != expected_receipt
        if original is not None and original.original_intent() != intent:
            raise ValueError("Memory replica target differs from its original durable intent")
        if original is None:
            if verified:
                raise ValueError("Memory replica confirmation has no durable original intent")
            cur.execute("SELECT clock_timestamp() AS now")
            receipt = MemoryVectorReplicaReceipt(**intent.model_dump(), replica_operation_id=operation_id,
                status="intent_recorded", intent_at=cur.fetchone()["now"], verified_at=None)
            cur.execute(f"""INSERT INTO {self.table}
                (replica_operation_id,memory_id,source_updated_at,redis_sha256,record)
                VALUES(%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING""",
                (operation_id, source.id, source.updated_at, target.redis_sha256, receipt.model_dump_json()))
            original = receipt
        if verified and original.status != "verified":
            cur.execute("SELECT clock_timestamp() AS now")
            receipt = original.model_copy(update={"status": "verified", "verified_at": cur.fetchone()["now"]})
            cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE replica_operation_id=%s",
                (receipt.model_dump_json(), operation_id))
            if cur.rowcount != 1:
                raise RuntimeError("Memory replica confirmation was not persisted")
            original = receipt
        observed = self.read(cur, operation_id, lock=True)
        if observed != original:
            raise RuntimeError("Memory replica receipt postimage differs from its intended observation")
        if self.read_source(cur, source.id, lock=True) != source:
            raise MemoryVectorReplicaSourceChanged("Memory replica source changed during receipt observation")
        if confirmation_reused:
            LOGGER.info("memory_vector_replica_confirmation_reused", extra={
                "operation_id": observed.replica_operation_id, "receipt_status": observed.status,
                "automatic_replay": False,
            })
        return observed
