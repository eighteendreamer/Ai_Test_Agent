"""Persist an exact Memory target query before I/O, without publishing a replica."""
from __future__ import annotations

from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_parts, postgres_relation_sql
from src.infrastructure.postgres_memory_evidence import evidence_table_exists, initialize_memory_evidence
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory_vector_replica import MemoryVectorReplicaTargetQueryRecord, MemoryVectorReplicaTargetQueryRequest


class PostgresMemoryVectorReplicaQueries:
    def __init__(self, settings, operations):
        relation = settings.database.postgres_memory_table
        self.memory = postgres_relation_sql(postgres_relation_parts(relation))
        self.table = derived_postgres_table(relation, "vec_queries")
        self.operations = operations

    def read(self, cur, operation_id, query_id, *, lock=False):
        if not evidence_table_exists(cur, self.table):
            return None
        cur.execute(f"SELECT query_id,replica_operation_id,record::text AS record FROM {self.table} "
            "WHERE query_id=%s" + (" FOR UPDATE" if lock else ""), (query_id,))
        row = cur.fetchone()
        if row is None:
            return None
        record = MemoryVectorReplicaTargetQueryRecord.model_validate_json(row["record"])
        if (row["query_id"], row["replica_operation_id"]) != (record.query_id, record.replica_operation_id):
            raise ValueError("Memory target query index differs from its immutable record")
        if record.replica_operation_id != operation_id:
            raise ValueError("Memory target query belongs to a different operation")
        return record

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
        initialize_memory_evidence(cur, memory=self.memory, table=self.table,
            resource="memory_vector_replica_target_queries_init_v1", definition="""
            query_id TEXT PRIMARY KEY, replica_operation_id TEXT NOT NULL, record JSONB NOT NULL""")
        cur.execute("SELECT clock_timestamp() AS now")
        candidate = MemoryVectorReplicaTargetQueryRecord(schema_version=1, query_id=query_id,
            replica_operation_id=operation_id, request=request, requested_at=cur.fetchone()["now"], status="requested")
        cur.execute(f"INSERT INTO {self.table} (query_id,replica_operation_id,record) VALUES (%s,%s,%s::jsonb) "
            "ON CONFLICT DO NOTHING", (query_id, operation_id, candidate.model_dump_json()))
        created = cur.rowcount == 1
        observed = self.read(cur, operation_id, query_id, lock=True)
        if observed is None or (created and observed != candidate):
            raise RuntimeError("Memory target query request postimage changed during its transaction")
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
        cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE query_id=%s",
            (candidate.model_dump_json(), pending.query_id))
        if cur.rowcount != 1 or self.read(cur, pending.replica_operation_id, pending.query_id) != candidate:
            raise RuntimeError("Memory target query result postimage changed during its transaction")
        if self._authority(cur, pending.request) != authority:
            raise RuntimeError("Memory target query changed authority during its transaction")
        return candidate
