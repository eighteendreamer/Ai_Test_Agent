from __future__ import annotations

import asyncio
import json
import logging
import re
from typing import TYPE_CHECKING
from datetime import datetime
from time import perf_counter
from uuid import uuid4

if TYPE_CHECKING:
    from src.runtime.framework_application_projection import FrameworkProjectionWrite

from src.application.observability.business_metrics import (
    POSTGRES_VECTOR_STORE,
    vector_errors_total,
    vector_queries_total,
    vector_query_seconds,
)
from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_schema_lifecycle import PostgresSchemaRelation, initialize_postgres_component
from src.infrastructure.postgres_memory_embedding_operations import PostgresMemoryEmbeddingOperations
from src.infrastructure.postgres_memory_vector_replica_operations import PostgresMemoryVectorReplicaOperations
from src.infrastructure.postgres_memory_vector_replica_queries import PostgresMemoryVectorReplicaQueries
from src.infrastructure.postgres_memory_vector_replica_repairs import PostgresMemoryVectorReplicaRepairs
from src.infrastructure.postgres_page_memory_projections import PostgresPageMemoryProjections
from src.infrastructure.storage_utils import ensure_utc_datetime, recent_day_buckets
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.memory import (
    MEMORY_EMBEDDING_OPERATION_ID_KEY,
    MEMORY_EMBEDDING_OPERATION_STATUS_KEY,
    MemoryPoint,
    MemorySearchRequest,
    MemoryWriteRequest,
    MemoryVectorRecord,
)
from src.schemas.page_memory_projection import PageMemoryIntent, PreparedPageMemory

LOGGER = logging.getLogger(__name__)
MEMORY_COLUMNS = (
    "id,scope,kind,content,summary,tags,session_id,turn_id,trace_id,source,stale,"
    "mode_key,metadata,embedding::text AS embedding,created_at,updated_at"
)


class PostgresVectorMemoryStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._backend = "postgres_pgvector"
        self._embedding_operations = PostgresMemoryEmbeddingOperations(settings)
        self._vector_replica_operations = PostgresMemoryVectorReplicaOperations(settings)
        self._vector_replica_queries = PostgresMemoryVectorReplicaQueries(settings, self._vector_replica_operations)
        self._vector_replica_repairs = PostgresMemoryVectorReplicaRepairs(settings, self._vector_replica_operations)
        self._page_projections = PostgresPageMemoryProjections(settings, self._embedding_operations)

    @property
    def backend(self) -> str:
        return self._backend

    async def initialize(self) -> None:
        await asyncio.to_thread(
            initialize_postgres_component, self._settings, "memory",
            (PostgresSchemaRelation(
                self._settings.database.postgres_memory_table,
                ("id", "scope", "kind", "content", "summary", "tags", "session_id", "turn_id",
                    "trace_id", "source", "stale", "mode_key", "metadata", "embedding", "created_at", "updated_at"),
                conflict_keys=(("id",),),
            ),), self._initialize_sync, verify=self._verify_runtime_schema,
        )

    def _verify_runtime_schema(self, cur) -> None:
        # Match the original maintenance normalization to unbounded VECTOR.
        # PostgreSQL pg_attribute and pgvector 0.8.6 CheckExpectedDim use -1
        # for the unrestricted typmod; never normalize or drop indexes here.
        table = self._settings.database.postgres_memory_table
        cur.execute("SELECT atttypid='vector'::regtype AS vector_type,atttypmod "
            "FROM pg_catalog.pg_attribute WHERE attrelid=to_regclass(%s) "
            "AND attname='embedding' AND NOT attisdropped", (table,))
        column = cur.fetchone()
        if not column["vector_type"] or column["atttypmod"] != -1:
            LOGGER.warning("memory_preinitialized_vector_unavailable", extra={
                "schema_component": "memory", "schema_mode": "preinitialized",
                "schema_relation": table, "schema_reason": "unbounded_vector_required"})
            raise ValueError("Memory embedding must be preinitialized by maintenance as unbounded vector")

    async def initialize_evidence(self) -> None:
        """Explicit maintenance only; do not alter Memory or execute effects."""
        await asyncio.to_thread(self._initialize_evidence_sync)

    def _initialize_evidence_sync(self) -> None:
        with self._connect() as conn, conn.cursor() as cur:
            # Require the existing source even when all journals already exist.
            cur.execute("SELECT %s::regclass AS relation", (self._embedding_operations.memory,))
            cur.fetchone()
            self._embedding_operations.initialize(cur)
            self._vector_replica_operations.initialize(cur)
            self._vector_replica_queries.journal.initialize(cur)
            self._vector_replica_repairs.journal.initialize(cur)

    async def refresh_connection_status(self) -> str:
        try:
            await asyncio.to_thread(self._healthcheck_sync)
            return self._backend
        except Exception:
            return f"{self._backend}_unavailable"

    async def write(self, request: MemoryWriteRequest, *,
        framework_projection: FrameworkProjectionWrite | None = None,
        framework_memory_execution=None, page_projection: PageMemoryIntent | None = None) -> MemoryPoint | None:
        if framework_memory_execution is None:
            reserved = {MEMORY_EMBEDDING_OPERATION_ID_KEY, MEMORY_EMBEDDING_OPERATION_STATUS_KEY}
            if reserved.intersection(request.metadata):
                request = request.model_copy(update={
                    "metadata": {key: value for key, value in request.metadata.items() if key not in reserved},
                })
        try:
            options = {}
            if framework_projection is not None:
                options["framework_projection"] = framework_projection
            if framework_memory_execution is not None:
                options["framework_memory_execution"] = framework_memory_execution
            if page_projection is not None:
                options["page_projection"] = page_projection
            point = await asyncio.to_thread(self._write_sync, request, **options)
        except Exception as exc:
            if framework_projection is not None:
                LOGGER.warning("framework_observation_write_rejected", extra={
                    "binding_id": framework_projection.owner.binding.binding_id,
                    "observation_id": request.metadata.get("memory_id"), "error_type": type(exc).__name__})
            if framework_memory_execution is not None:
                LOGGER.warning("framework_turn_memory_write_rejected", extra={
                    "binding_id": framework_memory_execution.owner.binding.binding_id,
                    "request_id": framework_memory_execution.request_id,
                    "error_type": type(exc).__name__})
            raise
        if framework_projection is not None:
            LOGGER.info("framework_observation_row_saved", extra={
                "binding_id": framework_projection.owner.binding.binding_id, "observation_id": point.id})
        if framework_memory_execution is not None:
            LOGGER.info("framework_turn_memory_row_saved", extra={
                "binding_id": framework_memory_execution.owner.binding.binding_id,
                "request_id": framework_memory_execution.request_id,
                "memory_id": point.id})
        return point

    async def prepare_page_memory(self, intent: PageMemoryIntent) -> PreparedPageMemory:
        try:
            point = await self.write(intent.request, page_projection=intent)
            def read():
                with self._connect() as conn, conn.cursor() as cur:
                    return self._page_projections.read(cur, intent.memory_id)
            receipt = await asyncio.to_thread(read)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("page_memory_source_unconfirmed", extra={
                "operation_id": intent.memory_id, "error_type": type(exc).__name__, "automatic_replay": False})
            raise
        LOGGER.info("page_memory_source_prepared", extra={"operation_id": intent.memory_id,
            "session_id": intent.request.session_id, "turn_id": intent.request.turn_id})
        return PreparedPageMemory(point, receipt)

    async def reconcile_page_memory(self, memory_id):
        def read():
            with self._connect() as conn, conn.cursor() as cur:
                return self._page_projections.reconcile(cur, memory_id)
        try:
            report = await asyncio.to_thread(read)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("page_memory_reconciliation_rejected", extra={
                "operation_id": memory_id, "error_type": type(exc).__name__, "automatic_replay": False})
            raise
        LOGGER.info("page_memory_reconciliation_read", extra={"operation_id": memory_id,
            "status": report.status, "reason_code": report.reason_code, "automatic_replay": False})
        return report

    async def load_observation_projection(self, request: MemoryWriteRequest, *,
        framework_projection: FrameworkProjectionWrite) -> MemoryPoint | None:
        def read():
            from src.runtime.framework_observation_projection import prepare_memory_projection

            with self._connect() as conn, conn.cursor() as cur:
                _, _, _, row = prepare_memory_projection(cur, self._settings, framework_projection, request)
                return _observation_point(row) if row is not None else None
        try:
            point = await asyncio.to_thread(read)
        except Exception as exc:
            LOGGER.warning("framework_observation_read_rejected", extra={
                "binding_id": framework_projection.owner.binding.binding_id,
                "observation_id": request.metadata.get("memory_id"), "error_type": type(exc).__name__})
            raise
        if point is not None:
            LOGGER.info("framework_observation_row_reused", extra={
                "binding_id": framework_projection.owner.binding.binding_id, "observation_id": point.id})
        return point

    async def search(self, request: MemorySearchRequest) -> list[MemoryPoint]:
        return await self._timed_search(self._search_sync, request)

    async def search_candidates(
        self, request: MemorySearchRequest, point_ids: list[str],
    ) -> list[MemoryPoint]:
        if not point_ids:
            return []
        return await self._timed_search(
            self._search_sync, request, list(dict.fromkeys(point_ids))
        )

    @staticmethod
    async def _timed_search(reader, *args) -> list[MemoryPoint]:
        """Export similarity volume, failures and latency for the durable store."""
        started = perf_counter()
        try:
            return await asyncio.to_thread(reader, *args)
        except Exception:
            vector_errors_total().labels(store=POSTGRES_VECTOR_STORE).inc()
            raise
        finally:
            vector_queries_total().labels(store=POSTGRES_VECTOR_STORE).inc()
            vector_query_seconds().labels(store=POSTGRES_VECTOR_STORE).observe(
                max(0.0, perf_counter() - started)
            )

    async def list_points(self, request: MemorySearchRequest) -> list[MemoryPoint]:
        return await asyncio.to_thread(self._list_points_sync, request)

    async def vector_inventory(self, embedding_version: str) -> dict[int, int]:
        return await asyncio.to_thread(self._vector_inventory_sync, embedding_version)

    async def list_vector_records(
        self, embedding_version: str, *, after_id: str | None = None, limit: int = 64,
    ) -> list[MemoryVectorRecord]:
        return await asyncio.to_thread(self._list_vector_records_sync, embedding_version, after_id, limit)

    async def get_vector_record(self, memory_id: str) -> MemoryVectorRecord | None:
        return await asyncio.to_thread(self._get_vector_record_sync, memory_id)

    async def record_vector_replica_observation(self, source, target, *, verified, expected_receipt=None):
        from src.schemas.memory_vector_replica import memory_vector_replica_operation_id

        operation_id = memory_vector_replica_operation_id(source, target)
        try:
            def record():
                with self._connect() as conn, conn.cursor() as cur:
                    return self._vector_replica_operations.observe(cur, source, target, verified=verified,
                        expected_receipt=expected_receipt)
            receipt = await asyncio.to_thread(record)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_receipt_unconfirmed", extra={
                "memory_id": source.id, "operation_id": operation_id,
                "status": "unknown", "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_vector_replica_receipt_saved", extra={
            "memory_id": source.id, "operation_id": receipt.replica_operation_id,
            "status": receipt.status, "automatic_replay": False,
        })
        return receipt

    async def get_vector_replica_receipt(self, operation_id):
        def read():
            with self._connect() as conn, conn.cursor() as cur:
                return self._vector_replica_operations.read(cur, operation_id)
        return await asyncio.to_thread(read)

    async def reconcile_vector_replica(self, operation_id):
        return (await self.load_vector_replica_diagnostic(operation_id)).observation

    async def load_vector_replica_diagnostic(self, operation_id):
        def read():
            with self._connect() as conn, conn.cursor() as cur:
                return self._vector_replica_operations.diagnostic_snapshot(cur, operation_id)
        try:
            snapshot = await asyncio.to_thread(read)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_reconciliation_rejected", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise
        report = snapshot.observation
        LOGGER.info("memory_vector_replica_reconciliation_read", extra={
            "operation_id": operation_id, "memory_id": report.memory_id, "status": report.status,
            "reason_code": report.reason_code, "automatic_replay": False,
        })
        return snapshot

    async def _vector_query_transaction(self, operation_id, query_id, action, *, phase, read_only=False):
        def run():
            with self._connect() as conn, conn.cursor() as cur:
                if read_only:
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                return action(cur)
        try:
            result = await asyncio.to_thread(run)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_target_query_unconfirmed", extra={
                "operation_id": operation_id, "query_id": query_id, "error_type": type(exc).__name__,
                "phase": phase, "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_vector_replica_target_query_store_observed", extra={
            "operation_id": operation_id, "query_id": query_id, "phase": phase, "automatic_replay": False,
        })
        return result

    async def get_vector_replica_target_query(self, operation_id, query_id):
        return await self._vector_query_transaction(operation_id, query_id,
            lambda cur: self._vector_replica_queries.read(cur, operation_id, query_id), phase="read", read_only=True)

    async def begin_vector_replica_target_query(self, snapshot, query_id):
        return await self._vector_query_transaction(snapshot.observation.replica_operation_id, query_id,
            lambda cur: self._vector_replica_queries.begin(cur, snapshot, query_id), phase="begin")

    async def record_vector_replica_target_query(self, pending, observation):
        return await self._vector_query_transaction(pending.replica_operation_id, pending.query_id,
            lambda cur: self._vector_replica_queries.finish(cur, pending, observation), phase="record")

    async def _vector_repair_transaction(self, operation_id, repair_id, action, *, phase):
        def run():
            with self._connect() as conn, conn.cursor() as cur:
                return action(cur)
        try:
            result = await asyncio.to_thread(run)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_repair_store_unconfirmed", extra={
                "operation_id": operation_id, "repair_id": repair_id, "phase": phase,
                "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_vector_replica_repair_store_observed", extra={
            "operation_id": operation_id, "repair_id": repair_id, "phase": phase,
            "automatic_replay": False,
        })
        return result

    async def get_vector_replica_repair(self, operation_id, repair_id):
        return await self._vector_repair_transaction(operation_id, repair_id,
            lambda cur: self._vector_replica_repairs.read(cur, operation_id, repair_id), phase="read")

    async def begin_vector_replica_repair(self, snapshot, repair_id):
        return await self._vector_repair_transaction(snapshot.observation.replica_operation_id, repair_id,
            lambda cur: self._vector_replica_repairs.begin(cur, snapshot, repair_id), phase="begin")

    async def record_vector_replica_repair(self, pending, outcome):
        return await self._vector_repair_transaction(pending.replica_operation_id, pending.repair_id,
            lambda cur: self._vector_replica_repairs.finish(cur, pending, outcome), phase="record")

    def _vector_inventory_sync(self, embedding_version: str) -> dict[int, int]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT vector_dims(embedding) AS dimension, COUNT(*) AS total "
                    f"FROM {self._settings.database.postgres_memory_table} "
                    "WHERE embedding IS NOT NULL AND metadata->>'embedding_version' = %s "
                    "GROUP BY vector_dims(embedding)", (embedding_version,),
                )
                return {int(row["dimension"]): int(row["total"]) for row in cur.fetchall()}

    def _list_vector_records_sync(
        self, embedding_version: str, after_id: str | None, limit: int,
    ) -> list[MemoryVectorRecord]:
        if limit <= 0:
            raise ValueError("Vector export page size must be positive")
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id, embedding::text AS embedding, stale, metadata, updated_at "
                    f"FROM {self._settings.database.postgres_memory_table} "
                    "WHERE embedding IS NOT NULL AND metadata->>'embedding_version' = %s "
                    "AND (%s::text IS NULL OR id > %s) ORDER BY id LIMIT %s",
                    (embedding_version, after_id, after_id, limit),
                )
                return [MemoryVectorRecord(
                    id=row["id"], embedding=json.loads(row["embedding"]),
                    stale=row["stale"], metadata=row["metadata"],
                    updated_at=ensure_utc_datetime(row["updated_at"]),
                ) for row in cur.fetchall()]

    def _get_vector_record_sync(self, memory_id: str) -> MemoryVectorRecord | None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT id, embedding::text AS embedding, stale, metadata, updated_at "
                    f"FROM {self._settings.database.postgres_memory_table} WHERE id=%s",
                    (memory_id,),
                )
                row = cur.fetchone()
                if row is None or row["embedding"] is None:
                    return None
                embedding = json.loads(row["embedding"])
                if not isinstance(embedding, list) or not embedding:
                    raise ValueError("Stored Memory vector is not a non-empty list")
                return MemoryVectorRecord(
                    id=row["id"], embedding=[float(value) for value in embedding],
                    stale=row["stale"], metadata=row["metadata"] or {},
                    updated_at=ensure_utc_datetime(row["updated_at"]),
                )

    async def count_documents(self, request: MemorySearchRequest) -> int:
        return await asyncio.to_thread(self._count_documents_sync, request)

    async def count_missing_embeddings(self) -> int:
        return await asyncio.to_thread(self._count_missing_embeddings_sync)

    async def count_memory_embedding_operation_receipts(self) -> int:
        return await asyncio.to_thread(self._count_memory_embedding_operation_receipts_sync)

    async def list_missing_embeddings(self, limit: int) -> list[MemoryPoint]:
        return await asyncio.to_thread(self._list_missing_embeddings_sync, limit)

    async def prepare_embedding_backfill(self, points):
        def prepare():
            with self._connect() as conn, conn.cursor() as cur:
                self._assert_embedding_owner(cur)
                return self._embedding_operations.prepare(cur, points, validate_rows=self._page_projections.validate_rows)
        try:
            work = await asyncio.to_thread(prepare)
            for item in work:
                LOGGER.info("memory_embedding_backfill_operation_prepared", extra={
                    "memory_id": item.operation.memory_id, "operation_id": item.operation.operation_id,
                    "status": item.operation.status, "automatic_replay": False,
                })
            return work
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_embedding_backfill_prepare_unconfirmed", extra={
                "request_count": len(points), "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise

    def _assert_embedding_owner(self, cur):
        from src.runtime.execution_context import current_framework_owner
        from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction

        owner = current_framework_owner()
        if owner is not None:
            configure_runtime_owner_transaction(cur, self._settings)
            assert_runtime_owner(cur, self._settings, owner)

    async def record_embedding_backfill_outcomes(self, operations):
        def record():
            with self._connect() as conn, conn.cursor() as cur:
                self._embedding_operations.record_outcomes(cur, operations)
        try:
            await asyncio.to_thread(record)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_embedding_backfill_outcome_unconfirmed", extra={
                "request_count": len(operations), "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise

    async def get_embedding_backfill_operation(self, operation_id):
        def read():
            with self._connect() as conn, conn.cursor() as cur:
                return self._embedding_operations.read(cur, operation_id) if self._embedding_operations.exists(cur) else None
        try:
            return await asyncio.to_thread(read)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_embedding_backfill_read_rejected", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise

    async def reconcile_embedding_backfill(self, operation_id):
        def read():
            with self._connect() as conn, conn.cursor() as cur:
                return self._embedding_operations.reconcile(cur, operation_id)
        try:
            report = await asyncio.to_thread(read)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_embedding_backfill_reconciliation_rejected", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_embedding_backfill_reconciliation_read", extra={
            "operation_id": operation_id, "memory_id": report.memory_id, "status": report.status,
            "reason_code": report.reason_code, "automatic_replay": False,
        })
        return report

    async def apply_embedding_backfill(self, operations):
        try:
            # The existing locked response gate constructs vectors from the
            # authoritative receipt; do not access caller material before it.
            updated = await asyncio.to_thread(self._update_embeddings_sync, [], operations)
            for operation in operations:
                LOGGER.info("memory_embedding_backfill_application_observed", extra={
                    "memory_id": operation.memory_id, "operation_id": operation.operation_id, "status": "completed",
                })
            return updated
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_embedding_backfill_apply_unconfirmed", extra={
                "request_count": len(operations), "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise

    async def update_embeddings(
        self,
        items: list[tuple[str, list[float], dict]],
    ) -> int:
        return await asyncio.to_thread(self._update_embeddings_sync, items)

    def _initialize_sync(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._settings.database.postgres_memory_table} (
                        id TEXT PRIMARY KEY,
                        scope TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        content TEXT NOT NULL,
                        summary TEXT NOT NULL DEFAULT '',
                        tags TEXT[] NOT NULL DEFAULT ARRAY[]::TEXT[],
                        session_id TEXT NULL,
                        turn_id TEXT NULL,
                        trace_id TEXT NULL,
                        source TEXT NULL,
                        stale BOOLEAN NOT NULL DEFAULT FALSE,
                        mode_key TEXT NOT NULL DEFAULT 'default',
                        metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        embedding VECTOR NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                # The project has not entered production and no fixed-dimension
                # compatibility branch is required.  Normalize an already
                # initialized development table so the active Embedding model's
                # detected dimension (for example 4096) is accepted.
                cur.execute(
                    f"ALTER TABLE {self._settings.database.postgres_memory_table} "
                    "ALTER COLUMN embedding TYPE VECTOR USING embedding::vector"
                )
                cur.execute(
                    f"DROP INDEX IF EXISTS idx_{self._settings.database.postgres_memory_table}_embedding"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_session_updated "
                    f"ON {self._settings.database.postgres_memory_table} (session_id, updated_at DESC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_scope "
                    f"ON {self._settings.database.postgres_memory_table} (scope)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_kind "
                    f"ON {self._settings.database.postgres_memory_table} (kind)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_stale "
                    f"ON {self._settings.database.postgres_memory_table} (stale)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_created "
                    f"ON {self._settings.database.postgres_memory_table} (created_at DESC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_tags "
                    f"ON {self._settings.database.postgres_memory_table} USING GIN (tags)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS idx_{self._settings.database.postgres_memory_table}_metadata "
                    f"ON {self._settings.database.postgres_memory_table} USING GIN (metadata)"
                )

    def _healthcheck_sync(self) -> None:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()

    def _write_sync(self, request: MemoryWriteRequest,
        framework_projection: FrameworkProjectionWrite | None = None,
        framework_memory_execution=None, page_projection: PageMemoryIntent | None = None) -> MemoryPoint | None:
        if page_projection is not None and (framework_projection is not None or framework_memory_execution is not None
            or request != page_projection.request):
            raise ValueError("Page Memory must use only its exact frozen request")
        now = datetime.utcnow()
        point_id = str(framework_memory_execution.request_id) if framework_memory_execution is not None else str(
            request.metadata.get("memory_id") or request.metadata.get("id") or uuid4()
        )
        stored_metadata = dict(request.metadata or {})
        embedding = self._extract_embedding(stored_metadata)
        stored_metadata.pop("embedding", None)
        point = MemoryPoint(
            id=point_id,
            scope=request.scope,
            kind=request.kind,
            content=request.content,
            summary=request.summary,
            tags=request.tags,
            session_id=request.session_id,
            turn_id=request.turn_id,
            trace_id=request.trace_id,
            source=request.source,
            stale=request.stale,
            created_at=now,
            updated_at=now,
            metadata=stored_metadata,
        )
        mode_key = str(stored_metadata.get("mode_key") or "default")
        metadata_json = json.dumps(stored_metadata, ensure_ascii=False)
        with self._connect() as conn:
            with conn.cursor() as cur:
                if request.turn_lease_token:
                    cur.execute(
                        f"""
                        SELECT 1 FROM {self._settings.database.postgres_session_table}
                        WHERE id = %s
                          AND metadata->>'turn_lease_token' = %s
                          AND (metadata->>'turn_lease_expires_at')::timestamptz > now()
                        FOR UPDATE
                        """,
                        (request.session_id, request.turn_lease_token),
                    )
                    if cur.fetchone() is None:
                        raise ContinuationLeaseLostError(
                            "Turn execution lease is no longer active for memory write."
                        )
                if request.compaction_key or request.compaction_owner_id:
                    self._assert_compaction_owner(cur, request)
                if page_projection is not None:
                    existing = self._page_projections.prepare(cur, page_projection)
                    if existing is not None:
                        return _observation_point(existing)
                if framework_projection is not None:
                    from src.runtime.framework_observation_projection import prepare_memory_projection

                    projection_stage, observation_asset, observation, existing = prepare_memory_projection(
                        cur, self._settings, framework_projection, request)
                    if existing is not None:
                        return _observation_point(existing)
                    point.created_at = observation.created_at
                memory_execution_stage = memory_execution_plan = memory_execution_receipt = memory_existing = None
                if framework_memory_execution is not None:
                    from src.runtime.framework_turn_memory_projection import prepare_memory_row_projection

                    (memory_execution_stage, memory_execution_plan, memory_execution_receipt,
                        memory_existing) = prepare_memory_row_projection(
                            cur, self._settings, framework_memory_execution, request, point_id)
                    if memory_existing is not None:
                        return _observation_point(memory_existing)
                conflict_clause = "ON CONFLICT (id) DO NOTHING" if framework_projection is not None else f"""
                    ON CONFLICT (id) DO UPDATE SET
                        scope = EXCLUDED.scope,
                        kind = EXCLUDED.kind,
                        content = EXCLUDED.content,
                        summary = EXCLUDED.summary,
                        tags = EXCLUDED.tags,
                        session_id = EXCLUDED.session_id,
                        turn_id = EXCLUDED.turn_id,
                        trace_id = EXCLUDED.trace_id,
                        source = EXCLUDED.source,
                        stale = EXCLUDED.stale,
                        mode_key = EXCLUDED.mode_key,
                        metadata = EXCLUDED.metadata,
                        embedding = COALESCE(EXCLUDED.embedding, {self._settings.database.postgres_memory_table}.embedding),
                        updated_at = GREATEST(
                            clock_timestamp(),
                            {self._settings.database.postgres_memory_table}.updated_at + INTERVAL '1 microsecond'
                        )
                """
                if framework_memory_execution is not None or page_projection is not None:
                    conflict_clause = "ON CONFLICT (id) DO NOTHING"
                cur.execute(
                    f"""
                    INSERT INTO {self._settings.database.postgres_memory_table} (
                        id, scope, kind, content, summary, tags, session_id, turn_id, trace_id,
                        source, stale, mode_key, metadata, embedding, created_at, updated_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s::jsonb, %s, %s, clock_timestamp()
                    )
                    {conflict_clause}
                    RETURNING updated_at
                    """,
                    (
                        point.id,
                        point.scope,
                        point.kind,
                        point.content,
                        point.summary,
                        point.tags,
                        point.session_id,
                        point.turn_id,
                        point.trace_id,
                        point.source,
                        point.stale,
                        mode_key,
                        metadata_json,
                        embedding,
                        point.created_at,
                    ),
                )
                row = cur.fetchone()
                if page_projection is not None:
                    if row is None:
                        raise RuntimeError("Page Memory row appeared without its original source receipt")
                    cur.execute(f"SELECT {MEMORY_COLUMNS} FROM {self._settings.database.postgres_memory_table} WHERE id=%s", (point.id,))
                    row = cur.fetchone()
                    self._page_projections.record(cur, page_projection, dict(row))
                if framework_projection is not None:
                    from src.runtime.framework_application_projection import _require
                    from src.runtime.framework_observation_projection import record_memory_projection

                    _require(row is not None, "Observation row appeared after original intent validation")
                    record_memory_projection(cur, self._settings, framework_projection,
                        projection_stage, observation_asset, point)
                if framework_memory_execution is not None:
                    from src.runtime.framework_turn_memory_projection import record_memory_row_projection

                    cur.execute(
                        f"SELECT {MEMORY_COLUMNS} FROM {self._settings.database.postgres_memory_table} "
                        "WHERE id=%s FOR UPDATE", (point.id,))
                    row = cur.fetchone()
                    if row is None:
                        raise RuntimeError("Memory row disappeared before its execution receipt")
                    record_memory_row_projection(
                        cur, self._settings, framework_memory_execution, memory_execution_stage,
                        memory_execution_plan, memory_execution_receipt, dict(row), memory_id=point.id,
                    )
                point.updated_at = ensure_utc_datetime(row["updated_at"])
        return point

    def _assert_compaction_owner(self, cur, request: MemoryWriteRequest) -> None:
        if not request.compaction_key or not request.compaction_owner_id or not request.session_id:
            raise ValueError("Compaction memory write requires key, owner and session")
        table = self._settings.database.postgres_compaction_table
        # Hold the same claim row that begin/renew/complete update until the
        # memory UPSERT commits, as turn writes hold the owning session row.
        cur.execute(
            f"SELECT 1 FROM {table} WHERE compaction_key = %s AND session_id = %s FOR UPDATE",
            (request.compaction_key, request.session_id),
        )
        locked = cur.fetchone() is not None
        if locked:
            # Evaluate expiry after acquiring the lock, using the server clock;
            # a blocked transaction's NOW() can predate lease expiry.
            cur.execute(
                f"SELECT 1 FROM {table} WHERE compaction_key = %s "
                "AND status = 'running' AND claimed_by = %s "
                "AND claimed_until > clock_timestamp()",
                (request.compaction_key, request.compaction_owner_id),
            )
        if not locked or cur.fetchone() is None:
            LOGGER.warning("compaction_memory_write_fencing_rejected", extra={
                "session_id": request.session_id, "compaction_key": request.compaction_key,
            })
            raise ContinuationLeaseLostError("Compaction execution lease is no longer active for memory write")

    def _search_sync(
        self, request: MemorySearchRequest, point_ids: list[str] | None = None,
    ) -> list[MemoryPoint]:
        rows = self._select_rows(request, limit=max(request.top_k * 8, 40), point_ids=point_ids)
        tokens = [token for token in re.split(r"\W+", request.query.lower()) if token]
        query_embedding = self._extract_query_embedding(request)
        hits: list[MemoryPoint] = []
        for row in rows:
            metadata = row.get("metadata") or {}
            if not _match_metadata_filters(metadata, request.metadata_filters):
                continue
            score = _score_document(row, request.query, tokens)
            if query_embedding and row.get("vector_similarity") is not None:
                score += max(float(row["vector_similarity"]), 0.0) * 8.0
            if score <= 0:
                continue
            hits.append(
                MemoryPoint(
                    id=row["id"],
                    scope=row.get("scope", "session"),
                    kind=row.get("kind", "episodic"),
                    content=row.get("content") or "",
                    summary=row.get("summary") or "",
                    tags=list(row.get("tags") or []),
                    score=score,
                    session_id=row.get("session_id"),
                    turn_id=row.get("turn_id"),
                    trace_id=row.get("trace_id"),
                    source=row.get("source"),
                    stale=bool(row.get("stale")),
                    created_at=ensure_utc_datetime(row.get("created_at"))
                    or datetime.utcnow(),
                    updated_at=ensure_utc_datetime(row.get("updated_at"))
                    or datetime.utcnow(),
                    metadata=metadata,
                )
            )
        hits.sort(key=lambda item: (item.score or 0.0, item.updated_at), reverse=True)
        return hits[: request.top_k]

    def _list_points_sync(self, request: MemorySearchRequest) -> list[MemoryPoint]:
        rows = self._select_rows(request, limit=max(request.top_k, 1))
        points: list[MemoryPoint] = []
        for row in rows:
            metadata = row.get("metadata") or {}
            if not _match_metadata_filters(metadata, request.metadata_filters):
                continue
            points.append(
                MemoryPoint(
                    id=row["id"],
                    scope=row.get("scope", "session"),
                    kind=row.get("kind", "episodic"),
                    content=row.get("content") or "",
                    summary=row.get("summary") or "",
                    tags=list(row.get("tags") or []),
                    score=None,
                    session_id=row.get("session_id"),
                    turn_id=row.get("turn_id"),
                    trace_id=row.get("trace_id"),
                    source=row.get("source"),
                    stale=bool(row.get("stale")),
                    created_at=ensure_utc_datetime(row.get("created_at"))
                    or datetime.utcnow(),
                    updated_at=ensure_utc_datetime(row.get("updated_at"))
                    or datetime.utcnow(),
                    metadata=metadata,
                )
            )
        return points

    def _count_documents_sync(self, request: MemorySearchRequest) -> int:
        where_clause, params = self._build_where_clause(request)
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) AS total FROM {self._settings.database.postgres_memory_table} {where_clause}",
                    params,
                )
                row = cur.fetchone()
        return int((row or {}).get("total") or 0)

    def _count_missing_embeddings_sync(self) -> int:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) AS total FROM {self._settings.database.postgres_memory_table} "
                    "WHERE embedding IS NULL"
                )
                row = cur.fetchone()
        return int((row or {}).get("total") or 0)

    def _count_memory_embedding_operation_receipts_sync(self) -> int:
        with self._connect() as conn:
            with conn.cursor() as cur:
                blocked = self._embedding_operations.blocked(cur)
                cur.execute(
                    f"SELECT COUNT(*) AS total FROM {self._settings.database.postgres_memory_table} memory "
                    f"WHERE embedding IS NULL AND (metadata ? %s OR {blocked})",
                    (MEMORY_EMBEDDING_OPERATION_ID_KEY,),
                )
                row = cur.fetchone()
        return int((row or {}).get("total") or 0)

    def _list_missing_embeddings_sync(self, limit: int) -> list[MemoryPoint]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                blocked = self._embedding_operations.blocked(cur)
                cur.execute(
                    f"""
                    SELECT id, scope, kind, content, summary, tags, session_id, turn_id,
                           trace_id, source, stale, metadata, created_at, updated_at
                    FROM {self._settings.database.postgres_memory_table} memory
                    WHERE embedding IS NULL AND NOT (metadata ? %s) AND NOT ({blocked})
                    ORDER BY created_at ASC, id ASC
                    LIMIT %s
                    """,
                    (MEMORY_EMBEDDING_OPERATION_ID_KEY, max(int(limit), 1)),
                )
                rows = list(cur.fetchall() or [])
        return [
            MemoryPoint(
                id=row["id"],
                scope=row.get("scope", "session"),
                kind=row.get("kind", "episodic"),
                content=row.get("content") or "",
                summary=row.get("summary") or "",
                tags=list(row.get("tags") or []),
                session_id=row.get("session_id"),
                turn_id=row.get("turn_id"),
                trace_id=row.get("trace_id"),
                source=row.get("source"),
                stale=bool(row.get("stale")),
                created_at=ensure_utc_datetime(row.get("created_at"))
                or datetime.utcnow(),
                updated_at=ensure_utc_datetime(row.get("updated_at"))
                or datetime.utcnow(),
                metadata=row.get("metadata") or {},
            )
            for row in rows
        ]

    def _update_embeddings_sync(
        self,
        items: list[tuple[str, list[float], dict]],
        backfill_operations=None,
    ) -> int:
        if not items and not backfill_operations:
            return 0
        with self._connect() as conn:
            with conn.cursor() as cur:
                if backfill_operations is not None:
                    self._assert_embedding_owner(cur)
                    backfill_operations = self._embedding_operations.require_apply(cur, backfill_operations,
                        validate_rows=self._page_projections.validate_rows)
                    items = [(operation.memory_id, operation.response.vector, operation.response.metadata())
                        for operation in backfill_operations]
                if not items:
                    return 0
                values = [(self._serialize_embedding(vector), json.dumps(metadata, ensure_ascii=False), point_id)
                    for point_id, vector, metadata in items]
                cur.executemany(
                    f"""
                    UPDATE {self._settings.database.postgres_memory_table}
                    SET embedding=%s::vector,
                        metadata=metadata || %s::jsonb,
                        updated_at=GREATEST(clock_timestamp(), updated_at + INTERVAL '1 microsecond')
                    WHERE id=%s AND embedding IS NULL
                    """,
                    values,
                )
                updated = int(cur.rowcount or 0)
                if backfill_operations is not None:
                    if updated != len(backfill_operations):
                        raise RuntimeError("Backfill row application did not match its locked response batch")
                    self._embedding_operations.record_applied(cur, backfill_operations)
        return updated

    def _select_rows(
        self, request: MemorySearchRequest, limit: int, point_ids: list[str] | None = None,
    ) -> list[dict]:
        where_clause, params = self._build_where_clause(request)
        if point_ids is not None:
            where_clause = self._append_where_condition(where_clause, "id = ANY(%s)")
            params.append(point_ids)
        query_embedding = self._extract_query_embedding(request)
        version = request.metadata_filters.get("__embedding_version")
        with self._connect() as conn:
            with conn.cursor() as cur:
                if query_embedding and version:
                    serialized_embedding = self._serialize_embedding(query_embedding)
                    vector_where = self._append_where_condition(
                        where_clause,
                        "embedding IS NOT NULL AND vector_dims(embedding) = %s "
                        "AND metadata->>'embedding_version' = %s",
                    )
                    cur.execute(
                        f"""
                        SELECT id, scope, kind, content, summary, tags, session_id, turn_id, trace_id,
                               source, stale, metadata, created_at, updated_at,
                               CASE WHEN vector_dims(embedding) = %s
                                    AND metadata->>'embedding_version' = %s
                                    THEN 1 - (embedding <=> %s::vector)
                               END AS vector_similarity
                        FROM {self._settings.database.postgres_memory_table}
                        {vector_where}
                        ORDER BY vector_similarity DESC NULLS LAST
                        LIMIT %s
                        """,
                        [len(query_embedding), version, serialized_embedding,
                         *params, len(query_embedding), version, limit],
                    )
                    vector_rows = list(cur.fetchall() or [])
                    fallback_where = self._append_where_condition(
                        where_clause,
                        "embedding IS NULL",
                    )
                    cur.execute(
                        f"""
                        SELECT id, scope, kind, content, summary, tags, session_id, turn_id, trace_id,
                               source, stale, metadata, created_at, updated_at,
                               NULL::double precision AS vector_similarity
                        FROM {self._settings.database.postgres_memory_table}
                        {fallback_where}
                        ORDER BY updated_at DESC
                        LIMIT %s
                        """,
                        [*params, limit],
                    )
                    fallback_rows = list(cur.fetchall() or [])
                    return vector_rows + fallback_rows
                cur.execute(
                    f"""
                    SELECT id, scope, kind, content, summary, tags, session_id, turn_id, trace_id,
                           source, stale, metadata, created_at, updated_at,
                           NULL::double precision AS vector_similarity
                    FROM {self._settings.database.postgres_memory_table}
                    {where_clause}
                    ORDER BY updated_at DESC
                    LIMIT %s
                    """,
                    [*params, limit],
                )
                rows = cur.fetchall()
        return list(rows or [])

    @staticmethod
    def _append_where_condition(where_clause: str, condition: str) -> str:
        if where_clause:
            return f"{where_clause} AND {condition}"
        return f"WHERE {condition}"

    def _build_where_clause(self, request: MemorySearchRequest) -> tuple[str, list]:
        conditions: list[str] = []
        params: list = []
        day_buckets = (
            recent_day_buckets(request.day_window) if request.day_window > 0 else []
        )
        if day_buckets:
            conditions.append(
                "to_char(created_at AT TIME ZONE 'Asia/Shanghai', 'YYYY-MM-DD') = ANY(%s)"
            )
            params.append(day_buckets)
        if request.session_id is not None:
            conditions.append("session_id = %s")
            params.append(request.session_id)
        scopes = request.scopes or (
            [request.scope] if request.scope is not None else []
        )
        if scopes:
            conditions.append("scope = ANY(%s)")
            params.append(scopes)
        if request.kinds:
            conditions.append("kind = ANY(%s)")
            params.append(request.kinds)
        if request.tags:
            conditions.append("tags && %s")
            params.append(request.tags)
        if not request.include_stale:
            conditions.append("stale != TRUE")
        for key, value in request.metadata_filters.items():
            if str(key).startswith("__"):
                continue
            conditions.append("metadata ->> %s = %s")
            params.extend([str(key), str(value)])
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        return where_clause, params

    def _extract_embedding(self, metadata: dict) -> str | None:
        raw = metadata.get("embedding")
        if not isinstance(raw, list) or not raw:
            return None
        values: list[str] = []
        for item in raw:
            try:
                values.append(str(float(item)))
            except (TypeError, ValueError):
                return None
        return "[" + ",".join(values) + "]"

    @staticmethod
    def _serialize_embedding(embedding: list[float]) -> str:
        return "[" + ",".join(str(float(item)) for item in embedding) + "]"

    def _extract_query_embedding(
        self, request: MemorySearchRequest
    ) -> list[float] | None:
        raw = request.metadata_filters.get("__query_embedding")
        if not isinstance(raw, list) or not raw:
            return None
        try:
            return [float(item) for item in raw]
        except (TypeError, ValueError):
            return None

    def _connect(self):
        return postgres_connect(self._settings)


def _observation_point(row: dict) -> MemoryPoint:
    return MemoryPoint.model_validate({name: row[name] for name in MemoryPoint.model_fields if name in row})


def _match_metadata_filters(metadata: dict, filters: dict) -> bool:
    for key, value in filters.items():
        if str(key).startswith("__"):
            continue
        if metadata.get(key) != value:
            return False
    return True


def _score_document(document: dict, raw_query: str, tokens: list[str]) -> float:
    summary_text = str(document.get("summary") or "")
    content_text = str(document.get("content") or "")
    query = raw_query.strip().lower()
    haystacks = [
        summary_text.lower(),
        content_text.lower(),
        str(document.get("source") or "").lower(),
        " ".join(str(item).lower() for item in document.get("tags") or []),
    ]
    score = 0.0
    if query:
        for haystack in haystacks:
            if query in haystack:
                score += 6.0
    for token in tokens:
        for index, haystack in enumerate(haystacks):
            occurrences = haystack.count(token)
            if occurrences <= 0:
                continue
            if index == 0:
                score += occurrences * 3.0
            elif index == 1:
                score += occurrences * 2.0
            else:
                score += occurrences * 1.0
    return score
