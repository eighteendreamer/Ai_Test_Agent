"""Freeze page requests beside their source rows, before provider I/O.

No upstream counterpart (checked: framework observation/Turn Memory projections,
Memory embedding receipts, TestCaseEmbeddingTask): page tools have no finalizer
stage and are not formal case-version embedding jobs. Reuse the Memory writer
and embedding ledger; this journal grants neither tool replay nor a new owner.
"""
from __future__ import annotations

import logging
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_memory_evidence import evidence_table_exists, initialize_memory_evidence
from src.infrastructure.postgres_memory_embedding_operations import MemoryBackfillSourceChanged
from src.runtime.execution_context import current_framework_owner
from src.runtime.framework_tool_authority import lock_tool_authority
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction
from src.schemas.page_memory_projection import PageMemoryIntent, PageMemoryReceipt, PageMemoryReconciliation
from src.schemas.memory_embedding_backfill import backfill_input_sha256, backfill_operation_id
from src.schemas.framework_approval import approval_value_hash

LOGGER = logging.getLogger(__name__)


class PostgresPageMemoryProjections:
    def __init__(self, settings, embedding_operations):
        self.settings, self.operations = settings, embedding_operations
        self.table = derived_postgres_table(settings.database.postgres_memory_table, "page_ops")

    def _authorize(self, cur, intent):
        request, owner = intent.request, current_framework_owner()
        if owner is not None and (request.session_id, request.turn_id) != (owner.binding.session_id, owner.binding.turn_id):
            raise ValueError("Page Memory source differs from its framework binding")
        if intent.tool_job_id:
            job = lock_tool_authority(cur, self.settings, intent.tool_job_id)
            if (job is None or job["session_id"] != request.session_id or job["turn_id"] != request.turn_id
                or job["call_id"] != intent.source_call_id or job["tool_key"] != intent.source_tool_key
                or job["status"] != "running" or job["started_at"] is None):
                raise ValueError("Page Memory source differs from its running original ToolJob")
        elif owner is not None:
            configure_runtime_owner_transaction(cur, self.settings)
            assert_runtime_owner(cur, self.settings, owner)

    def read(self, cur, memory_id):
        receipt = self.find(cur, memory_id)
        if receipt is None:
            raise ValueError("Page Memory has no frozen original")
        return receipt

    def find(self, cur, memory_id):
        cur.execute(f"SELECT memory_id,record FROM {self.table} WHERE memory_id=%s", (memory_id,))
        row = cur.fetchone()
        return self._receipt(row) if row is not None else None

    def reconcile(self, cur, memory_id):
        # Same first-statement contract as the existing maintenance diagnostic.
        # Never initialize missing stores or require an active producer owner.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT transaction_timestamp() AS observed_at, pg_current_snapshot()::text AS snapshot_id")
        observation = cur.fetchone()
        source_present = evidence_table_exists(cur, self.table)
        memory_present = evidence_table_exists(cur, self.operations.memory)
        embedding_present = self.operations.exists(cur)
        row = None
        if memory_present:
            cur.execute(f"SELECT *,embedding::text AS embedding FROM {self.operations.memory} WHERE id=%s", (memory_id,))
            row = cur.fetchone()
        values = dict(**observation, memory_id=memory_id, source_store_present=source_present,
            memory_store_present=memory_present, embedding_store_present=embedding_present, memory_row_present=row is not None)
        receipt = self.find(cur, memory_id) if source_present else None
        if receipt is None:
            return PageMemoryReconciliation(**values, status="not_recorded",
                reason_code="source_not_recorded" if source_present else "source_store_missing")
        operation = self.operations.read(cur, receipt.embedding_operation_id) if embedding_present else None
        values.update(source_recorded=True, source_call_id=receipt.intent.source_call_id,
            source_ordinal=receipt.intent.source_ordinal, source_tool_key=receipt.intent.source_tool_key,
            tool_job_id=receipt.intent.tool_job_id, source_updated_at=receipt.source_updated_at,
            embedding_operation_id=receipt.embedding_operation_id,
            embedding_status=operation.status if operation is not None else None,
            response_recorded=operation is not None and operation.response is not None)
        try:
            self.require_row(cur, receipt, row)
        except MemoryBackfillSourceChanged:
            status = "drifted"
            reason = ("memory_store_missing" if not memory_present else "memory_row_missing" if row is None
                else "source_proof_mismatch")
        else:
            if operation is None:
                status, reason = "source_verified", "embedding_not_recorded"
            elif operation.applied_at is not None:
                status, reason = "completed", "all_page_evidence_verified"
            else:
                status, reason = {
                    "invoking": ("unknown", "embedding_effect_unknown"),
                    "unknown": ("unknown", "embedding_effect_unknown"),
                    "unavailable": ("unavailable", "embedding_configuration_unavailable"),
                    "completed": ("response_saved", "embedding_response_saved"),
                }[operation.status]
        return PageMemoryReconciliation(**values, status=status, reason_code=reason)

    @staticmethod
    def _receipt(row):
        receipt = PageMemoryReceipt.model_validate(row["record"])
        if row["memory_id"] != receipt.intent.memory_id:
            raise ValueError("Page Memory index differs from its original identity")
        return receipt

    def validate_rows(self, cur, rows):
        """Read immutable source receipts under the caller's Memory row locks.

        Do not take source-row locks here: source preparation locks source→Memory.
        Its atomic source/Memory insert is already visible when this row exists.
        """
        if not rows or not evidence_table_exists(cur, self.table):
            return
        cur.execute(f"SELECT memory_id,record FROM {self.table} WHERE memory_id=ANY(%s)", (list(rows),))
        for original in cur.fetchall():
            receipt = self._receipt(original)
            self.require_row(cur, receipt, rows.get(receipt.intent.memory_id))

    def require_row(self, cur, receipt, row):
        """All page reentry, maintenance preparation and application use this proof."""
        intent = receipt.intent
        try:
            operation = (self.operations.read(cur, receipt.embedding_operation_id)
                if self.operations.exists(cur) else None)
            if operation is not None and (operation.memory_id != intent.memory_id
                or operation.request_sha256 != backfill_input_sha256(intent.request)):
                raise MemoryBackfillSourceChanged("Page embedding response differs from its original request")
            if row is None:
                raise MemoryBackfillSourceChanged("Original page Memory row changed or disappeared")
            source = dict(row)
            if operation is not None and operation.applied_at is not None:
                if self.operations.row_hash(row) != operation.applied_row_sha256:
                    raise MemoryBackfillSourceChanged("Original page Memory row changed or disappeared")
                metadata = dict(row["metadata"])
                response_metadata = operation.response.metadata()
                observed = {key: metadata.pop(key, None) for key in response_metadata}
                if approval_value_hash(observed) != approval_value_hash(response_metadata):
                    raise MemoryBackfillSourceChanged("Applied page embedding metadata differs from its response")
                # Reverse only the original UPDATE's authorized fields. An
                # embedding proof cannot promote drift in the frozen source.
                source.update(metadata=metadata, embedding=None, updated_at=receipt.source_updated_at)
            if self.operations.row_hash(source) != receipt.source_row_sha256:
                raise MemoryBackfillSourceChanged("Original page Memory row changed or disappeared")
        except MemoryBackfillSourceChanged:
            LOGGER.warning("page_memory_source_drifted", extra={"operation_id": intent.memory_id,
                "status": "drifted", "error_type": "MemoryBackfillSourceChanged", "automatic_replay": False})
            raise
        return row

    def prepare(self, cur, intent):
        intent = PageMemoryIntent.model_validate_json(intent.model_dump_json())
        self._authorize(cur, intent)
        initialize_memory_evidence(cur, memory=self.operations.memory, table=self.table,
            resource="page_memory_projections_init_v1", definition="memory_id TEXT PRIMARY KEY, record JSONB NOT NULL")
        # An uncommitted intent serializes first insertions. Only the complete
        # row+receipt transaction is externally visible; a crash rolls both back.
        cur.execute(f"INSERT INTO {self.table}(memory_id,record) VALUES(%s,%s::jsonb) "
            "ON CONFLICT(memory_id) DO NOTHING RETURNING memory_id",
            (intent.memory_id, intent.model_dump_json()))
        inserted = cur.fetchone() is not None
        cur.execute(f"SELECT memory_id FROM {self.table} WHERE memory_id=%s FOR UPDATE", (intent.memory_id,))
        cur.fetchone()
        cur.execute(f"SELECT *,embedding::text AS embedding FROM {self.operations.memory} WHERE id=%s FOR UPDATE", (intent.memory_id,))
        row = cur.fetchone()
        if inserted:
            if row is not None:
                raise MemoryBackfillSourceChanged("Existing page row has no atomic source receipt")
            return None
        receipt = self.read(cur, intent.memory_id)
        if receipt.intent != intent:
            raise MemoryBackfillSourceChanged("Page request differs from its frozen original")
        return self.require_row(cur, receipt, row)

    def record(self, cur, intent, row):
        receipt = PageMemoryReceipt(intent=intent, source_updated_at=row["updated_at"],
            source_row_sha256=self.operations.row_hash(row),
            embedding_operation_id=backfill_operation_id(intent.memory_id, row["updated_at"]))
        cur.execute(f"UPDATE {self.table} SET record=%s::jsonb WHERE memory_id=%s",
            (receipt.model_dump_json(), intent.memory_id))
