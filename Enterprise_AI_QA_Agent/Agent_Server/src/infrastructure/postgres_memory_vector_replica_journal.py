"""Shared transaction and postimage rules for Memory replica query/repair journals."""
from __future__ import annotations

from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_parts, postgres_relation_sql
from src.infrastructure.postgres_memory_evidence import evidence_table_exists, initialize_memory_evidence


class PostgresMemoryVectorReplicaJournal:
    def __init__(self, settings, *, suffix, resource, record_model, id_field, id_column):
        relation = settings.database.postgres_memory_table
        self.memory = postgres_relation_sql(postgres_relation_parts(relation))
        self.table = derived_postgres_table(relation, suffix)
        self.resource, self.record_model, self.id_field, self.id_column = resource, record_model, id_field, id_column

    def read(self, cur, operation_id, entry_id, *, lock=False):
        if not evidence_table_exists(cur, self.table):
            return None
        cur.execute(f"SELECT {self.id_column} AS journal_id,replica_operation_id,record::text AS record FROM {self.table} "
            f"WHERE {self.id_column}=%s" + (" FOR UPDATE" if lock else ""), (entry_id,))
        row = cur.fetchone()
        if row is None:
            return None
        record = self.record_model.model_validate_json(row["record"])
        if (row["journal_id"], row["replica_operation_id"]) != (
            getattr(record, self.id_field), record.replica_operation_id):
            raise ValueError("Memory replica journal index differs from its immutable record")
        if record.replica_operation_id != operation_id:
            raise ValueError("Memory replica journal belongs to a different operation")
        return record

    def initialize(self, cur):
        initialize_memory_evidence(cur, memory=self.memory, table=self.table,
            resource=self.resource, definition=f"""
            {self.id_column} TEXT PRIMARY KEY, replica_operation_id TEXT NOT NULL, record JSONB NOT NULL""")

    def begin(self, cur, operation_id, entry_id, candidate):
        self.initialize(cur)
        cur.execute(f"INSERT INTO {self.table} ({self.id_column},replica_operation_id,record) VALUES (%s,%s,%s::jsonb) "
            "ON CONFLICT DO NOTHING", (entry_id, operation_id, candidate.model_dump_json()))
        created = cur.rowcount == 1
        observed = self.read(cur, operation_id, entry_id, lock=True)
        if observed is None or (created and observed != candidate):
            raise RuntimeError("Memory replica journal request postimage changed during its transaction")
        return observed, created

    def finish(self, cur, operation_id, entry_id, pending, candidate, *, is_same_terminal):
        if pending.status != "requested":
            raise ValueError("Memory replica journal result requires its requested original")
        current = self.read(cur, operation_id, entry_id, lock=True)
        if current is None or getattr(current, self.id_field) != getattr(pending, self.id_field):
            raise ValueError("Memory replica journal request identity differs before recording its result")
        if (current.request, current.requested_at, current.schema_version, current.scope) != (
            pending.request, pending.requested_at, pending.schema_version, pending.scope):
            raise ValueError("Memory replica journal request changed before recording its result")
        if current != pending:
            if current.status != "requested" and is_same_terminal(current, candidate):
                return current
            raise ValueError("Memory replica journal original differs before recording its result")
        cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE {self.id_column}=%s",
            (candidate.model_dump_json(), entry_id))
        if cur.rowcount != 1 or self.read(cur, operation_id, entry_id) != candidate:
            raise RuntimeError("Memory replica journal result postimage changed during its transaction")
        return candidate
