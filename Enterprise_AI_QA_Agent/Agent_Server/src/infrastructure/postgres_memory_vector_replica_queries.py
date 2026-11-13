"""Persist an exact Memory target query before I/O, without publishing a replica."""
from __future__ import annotations

from src.infrastructure.postgres_memory_vector_replica_journal import PostgresMemoryVectorReplicaJournal
from src.infrastructure.postgres_memory_evidence import evidence_table_exists
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory_vector_replica import MemoryVectorReplicaTargetQueryRecord, MemoryVectorReplicaTargetQueryRequest


class PostgresMemoryVectorReplicaQueries:
    def __init__(self, settings, operations):
        self.operations = operations
        self.journal = PostgresMemoryVectorReplicaJournal(settings, suffix="vec_queries",
            resource="memory_vector_replica_target_queries_init_v1",
            record_model=MemoryVectorReplicaTargetQueryRecord, id_field="query_id", id_column="query_id")
        self.memory, self.table = self.journal.memory, self.journal.table

    def read(self, cur, operation_id, query_id, *, lock=False):
        return self.journal.read(cur, operation_id, query_id, lock=lock)

    def _authority(self, cur, request, *, lock=False):
        source_present = evidence_table_exists(cur, self.memory)
        physical = None
        if source_present:
            cur.execute(f"SELECT to_jsonb(r) AS record FROM {self.memory} r WHERE id=%s" +
                (" FOR UPDATE" if lock else ""), (request.source_observation.memory_id,))
            row = cur.fetchone()
            physical = approval_value_hash(row["record"]) if row is not None else None
        receipt_present = self.operations.exists(cur)
        receipt = self.operations.read(cur, request.source_observation.replica_operation_id, lock=lock)
        return source_present, physical, receipt_present, receipt

    def begin(self, cur, snapshot, query_id):
        operation_id = snapshot.observation.replica_operation_id
        existing = self.read(cur, operation_id, query_id, lock=True)
        if existing is not None:
            return existing, False
        request = MemoryVectorReplicaTargetQueryRequest.from_snapshot(snapshot)
        authority = self._authority(cur, request, lock=True)
        if (authority[3] != snapshot.receipt
            or self.operations.read_source(cur, snapshot.source.id) != snapshot.source):
            raise ValueError("Memory target query original changed before dispatch")
        cur.execute("SELECT clock_timestamp() AS now")
        candidate = MemoryVectorReplicaTargetQueryRecord(schema_version=1, query_id=query_id,
            replica_operation_id=operation_id, request=request, requested_at=cur.fetchone()["now"], status="requested")
        observed, created = self.journal.begin(cur, operation_id, query_id, candidate)
        if self._authority(cur, request) != authority:
            raise RuntimeError("Memory target query changed authority during its transaction")
        return observed, created

    def finish(self, cur, pending, observation):
        authority = self._authority(cur, pending.request, lock=True)
        current = self.read(cur, pending.replica_operation_id, pending.query_id, lock=True)
        if current is None or current.request != pending.request or current.requested_at != pending.requested_at:
            raise ValueError("Memory target query request changed before recording its result")
        if current.status == "recorded":
            if current.observation != observation:
                raise ValueError("Memory target query result is immutable")
            return current
        if current != pending:
            raise ValueError("Memory target query original differs before recording its result")
        cur.execute("SELECT clock_timestamp() AS now")
        candidate = MemoryVectorReplicaTargetQueryRecord.model_validate({**pending.model_dump(),
            "status": "recorded", "observation": observation, "recorded_at": cur.fetchone()["now"]})
        candidate = self.journal.finish(cur, pending.replica_operation_id, pending.query_id,
            pending, candidate, is_same_terminal=lambda left, right: left.observation == right.observation)
        if self._authority(cur, pending.request) != authority:
            raise RuntimeError("Memory target query changed authority during its transaction")
        return candidate
