"""Durable authorization history for one explicit original-target repair attempt."""
from __future__ import annotations

from datetime import datetime, timezone

from src.infrastructure.postgres_memory_vector_replica_journal import PostgresMemoryVectorReplicaJournal
from src.infrastructure.postgres_memory_evidence import evidence_table_exists
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory_vector_replica import (
    MemoryVectorReplicaRepairRecord, MemoryVectorReplicaRepairRequest, memory_vector_source_sha256,
)


class PostgresMemoryVectorReplicaRepairs:
    def __init__(self, settings, operations):
        self.operations = operations
        self.journal = PostgresMemoryVectorReplicaJournal(settings, suffix="vec_repairs",
            resource="memory_vector_replica_repairs_init_v1", record_model=MemoryVectorReplicaRepairRecord,
            id_field="repair_id", id_column="repair_id")
        self.memory, self.table = self.journal.memory, self.journal.table

    def read(self, cur, operation_id, repair_id, *, lock=False):
        return self.journal.read(cur, operation_id, repair_id, lock=lock)

    def _authority(self, cur, request, *, lock=False):
        source = request.source_observation
        source_present = evidence_table_exists(cur, self.operations.memory)
        if source_present:
            current_source = self.operations.read_source(cur, source.memory_id, lock=lock)
            source_hash = None if current_source is None else memory_vector_source_sha256(current_source)
        else:
            source_hash = None
        receipt_present = self.operations.exists(cur)
        receipt = self.operations.read(cur, source.replica_operation_id, lock=lock) if receipt_present else None
        return source_present, source_hash, receipt_present, receipt

    def _matches_authority(self, request, authority, *, allow_confirmation=False):
        source = request.source_observation
        if not authority[0] or authority[1] != request.source_sha256 or authority[2] is False:
            return False
        receipt = authority[3]
        if receipt is None or receipt.replica_operation_id != source.replica_operation_id:
            return False
        if (receipt.memory_id != source.memory_id or receipt.source_updated_at != source.source_updated_at
            or receipt.embedding_version != source.embedding_version or receipt.intent_at != request.receipt_intent_at
            or receipt.source_sha256 != request.source_sha256
            or approval_value_hash(receipt.target.model_dump(mode="json")) != request.target_sha256):
            return False
        if source.receipt_status == "verified":
            return (receipt.status == "verified" and receipt.verified_at == source.verified_at
                and approval_value_hash(receipt.model_dump(mode="json")) == request.receipt_sha256)
        if receipt.status == "intent_recorded":
            return approval_value_hash(receipt.model_dump(mode="json")) == request.receipt_sha256
        if allow_confirmation and receipt.status == "verified":
            prior = receipt.model_copy(update={"status": "intent_recorded", "verified_at": None})
            return approval_value_hash(prior.model_dump(mode="json")) == request.receipt_sha256
        return False

    def begin(self, cur, snapshot, repair_id):
        operation_id = snapshot.observation.replica_operation_id
        existing = self.read(cur, operation_id, repair_id, lock=True)
        if existing is not None:
            return existing, False
        request = MemoryVectorReplicaRepairRequest.from_snapshot(snapshot)
        authority = self._authority(cur, request, lock=True)
        if (not self._matches_authority(request, authority)
            or self.operations.read_source(cur, snapshot.source.id) != snapshot.source):
            raise ValueError("Memory replica repair original changed before dispatch")
        cur.execute("SELECT clock_timestamp() AS now")
        candidate = MemoryVectorReplicaRepairRecord(schema_version=1, repair_id=repair_id,
            replica_operation_id=operation_id, request=request, requested_at=cur.fetchone()["now"], status="requested")
        pending, created = self.journal.begin(cur, operation_id, repair_id, candidate)
        if self._authority(cur, request) != authority:
            raise RuntimeError("Memory replica repair changed authority during its request transaction")
        return pending, created

    def finish(self, cur, pending, outcome):
        if outcome.status == "completed":
            authority = self._authority(cur, pending.request, lock=True)
            if not self._matches_authority(pending.request, authority, allow_confirmation=True):
                raise ValueError("Memory replica repair original changed before recording its result")
            if authority[3].status != "verified":
                raise ValueError("Memory replica repair completion requires its verified replica receipt")
        cur.execute("SELECT clock_timestamp() AS now")
        candidate = MemoryVectorReplicaRepairRecord.model_validate({**pending.model_dump(),
            "status": outcome.status, "outcome": outcome, "recorded_at": cur.fetchone()["now"]})
        result = self.journal.finish(cur, pending.replica_operation_id, pending.repair_id, pending, candidate,
            is_same_terminal=lambda left, right: left.outcome == right.outcome)
        if outcome.status == "completed":
            if self._authority(cur, pending.request) != authority:
                raise RuntimeError("Memory replica repair changed authority during its result transaction")
        return result
