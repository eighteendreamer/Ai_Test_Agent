from __future__ import annotations

import asyncio
from datetime import datetime
import hashlib
import logging
import os
import struct
from uuid import uuid4

import pytest
import pytest_asyncio

from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.core.config import get_settings
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory import MemoryPoint, MemoryVectorRecord, MemoryWriteRequest
from src.schemas.memory_vector_replica import (
    MemoryVectorReplicaIntent,
    MemoryVectorReplicaReceipt,
    MemoryVectorReplicaTarget,
    memory_vector_replica_metadata,
    memory_vector_replica_operation_id,
)
from tests.test_memory_embedding_backfill_receipts import memory_backfill


class Store:
    backend = "postgres_pgvector"

    def __init__(self):
        self.source = None
        self.receipts = {}

    async def write(self, request):
        now = datetime.now().astimezone()
        metadata = dict(request.metadata)
        vector = metadata.pop("embedding", None)
        self.source = (MemoryVectorRecord(id="m1", embedding=list(vector), stale=request.stale,
            metadata=metadata, updated_at=now) if vector else None)
        return MemoryPoint(id="m1", content=request.content, created_at=now, updated_at=now)

    async def get_vector_record(self, memory_id):
        return self.source if self.source is not None and self.source.id == memory_id else None

    async def record_vector_replica_observation(self, source, target, *, verified):
        intent = MemoryVectorReplicaIntent.from_source(source, target)
        operation_id = approval_value_hash(intent.model_dump(mode="json"))
        current = self.receipts.get(operation_id)
        if current is None:
            current = MemoryVectorReplicaReceipt(**intent.model_dump(), replica_operation_id=operation_id,
                status="intent_recorded", intent_at=datetime.now().astimezone(), verified_at=None)
        if verified and current.status != "verified":
            current = current.model_copy(update={"status": "verified", "verified_at": datetime.now().astimezone()})
        self.receipts[operation_id] = current
        return current


class Vector:
    def __init__(self): self.calls = []
    async def create_index(self, **kwargs): self.calls.append(("index", kwargs))
    def memory_replica_target(self, source):
        metadata = memory_vector_replica_metadata(source)
        return MemoryVectorReplicaTarget(
            redis_sha256="a" * 64,
            index_name=f"memory:{source.metadata['embedding_version']}",
            redis_key=f"memory:{source.id}",
            vector_sha256=hashlib.sha256(struct.pack(f"<{len(source.embedding)}f", *source.embedding)).hexdigest(),
            metadata_sha256=approval_value_hash(metadata),
        )
    async def matches_replica(self, **_kwargs): return getattr(self, "current", False)
    async def upsert(self, **kwargs):
        self.calls.append(("upsert", kwargs))
        self.current = True


class FailingVector(Vector):
    async def upsert(self, **kwargs):
        self.calls.append(("upsert", kwargs))
        raise ConnectionError("redis-vector-private-failure")


def test_memory_write_replicates_embedding_after_postgres():
    async def run():
        vector = Vector()
        service = MemoryRuntimeService(Store(), vector_store=vector)
        request = MemoryWriteRequest(content="x", metadata={"embedding": [1.0, 0.0], "embedding_version": "emb_v1"})
        point = await service._write_point(request)
        assert point.id == "m1"
        assert [item[0] for item in vector.calls] == ["index", "upsert"]
    asyncio.run(run())


@pytest.mark.asyncio
async def test_memory_write_without_embedding_skips_replica_reconciliation():
    class StoreWithoutVectorRead(Store):
        async def get_vector_record(self, _memory_id):
            raise AssertionError("unembedded Memory must not enter vector replica recovery")

    vector = Vector()
    service = MemoryRuntimeService(StoreWithoutVectorRead(), vector_store=vector)

    point = await service._write_point(MemoryWriteRequest(content="unembedded memory"))

    assert point.id == "m1"
    assert vector.calls == []


@pytest.mark.asyncio
async def test_memory_vector_replica_failure_is_visible_to_post_commit_effect(caplog):
    vector = FailingVector()
    service = MemoryRuntimeService(Store(), vector_store=vector)
    request = MemoryWriteRequest(
        content="private memory content",
        session_id="session-vector-failure",
        turn_id="turn-vector-failure",
        trace_id="trace-vector-failure",
        metadata={"embedding": [1.0, 0.0], "embedding_version": "emb_v1"},
    )

    with caplog.at_level(logging.WARNING):
        with pytest.raises(ConnectionError):
            await service._write_point(request)

    assert [item[0] for item in vector.calls] == ["index", "upsert"]
    record = next(
        record for record in caplog.records
        if record.getMessage() == "memory_vector_replica_write_failed"
    )
    assert record.memory_id == "m1"
    assert record.embedding_version == "emb_v1"
    assert record.status == "unknown"
    assert record.error_type == "ConnectionError"
    assert "redis-vector-private-failure" not in caplog.text
    assert "private memory content" not in caplog.text


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1" or os.getenv("RUN_LIVE_REDIS_TESTS") != "1",
    reason="set RUN_LIVE_POSTGRES_TESTS=1 and RUN_LIVE_REDIS_TESTS=1 for real PostgreSQL/Redis",
)
@pytest.mark.asyncio
async def test_memory_replica_ack_loss_keeps_a_durable_intent_for_the_committed_source():
    from src.infrastructure.redis_vector_store import RedisVectorStore

    suffix = uuid4().hex[:12]
    base = get_settings()
    table = f"memory_replica_{suffix}"
    settings = base.model_copy(update={"database": base.database.model_copy(
        update={"postgres_memory_table": table},
    )})

    class IsolatedRedis(RedisVectorStore):
        def index_name(self, entity, embedding_version):
            return f"qa:test:{suffix}:index:{embedding_version}"

        def prefix(self, entity, embedding_version):
            return f"qa:test:{suffix}:doc:{embedding_version}:"

        def active_key(self, entity):
            return f"qa:test:{suffix}:active:{entity}"

    store = PostgresVectorMemoryStore(settings)
    redis = IsolatedRedis(base.database.redis_url)
    memory_id = f"memory-{suffix}"
    version = f"fixture-{suffix}"
    point = None
    index = None
    try:
        await store.initialize()
        await redis.connect()
        index = await redis.create_index(entity="memory", embedding_version=version, dimension=3)
        service = MemoryRuntimeService(store, vector_store=redis)
        original_upsert = redis.upsert
        calls = 0

        async def upsert_then_lose_ack(**kwargs):
            nonlocal calls
            calls += 1
            await original_upsert(**kwargs)
            raise ConnectionError("injected Redis replica acknowledgement loss")

        redis.upsert = upsert_then_lose_ack
        with pytest.raises(ConnectionError, match="acknowledgement loss"):
            point = await service._write_point(MemoryWriteRequest(
                content="fixture replica source", summary="fixture summary",
                metadata={"memory_id": memory_id, "embedding": [0.25, 0.5, 0.75],
                    "embedding_version": version, "embedding_dimension": 3,
                    "project_id": "fixture-project", "environment": "qa"},
            ))

        assert calls == 1
        redis_key = redis.prefix("memory", version) + memory_id
        assert await redis._client.hget(redis_key, "_source_updated_at")
        assert await redis._client.hget(redis_key, "embedding") == redis.pack_vector([0.25, 0.5, 0.75])
        receipt_table = derived_postgres_table(table, "vec_replicas")
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) AS relation", (receipt_table,))
            assert cur.fetchone()["relation"] is not None, (
                "PostgreSQL and Redis show a committed replica effect, but its durable operation intent is absent"
            )
        source = await store.get_vector_record(memory_id)
        target = redis.memory_replica_target(source)
        operation_id = memory_vector_replica_operation_id(source, target)
        receipt = await store.get_vector_replica_receipt(operation_id)
        assert receipt is not None and receipt.status == "intent_recorded"
        assert await redis.matches_replica(entity="memory", embedding_version=version, point_id=memory_id,
            vector=source.embedding, metadata=memory_vector_replica_metadata(source),
            source_updated_at=source.updated_at)

        async def counting_upsert(**kwargs):
            nonlocal calls
            calls += 1
            await original_upsert(**kwargs)

        redis.upsert = counting_upsert
        await service._repair_vector_replica(memory_id)
        confirmed = await store.get_vector_replica_receipt(operation_id)
        assert confirmed is not None and confirmed.status == "verified"
        assert confirmed.original_intent() == receipt.original_intent()
        assert calls == 1

        redis_key = redis.prefix("memory", version) + memory_id
        original_revision = await redis._client.hget(redis_key, "_source_updated_at")
        await redis._client.hset(redis_key, mapping={
            "embedding": redis.pack_vector([0.75, 0.5, 0.25]), "project_id": "wrong-project",
        })
        assert await redis._client.hget(redis_key, "_source_updated_at") == original_revision
        assert not await redis.matches_replica(entity="memory", embedding_version=version, point_id=memory_id,
            vector=source.embedding, metadata=memory_vector_replica_metadata(source),
            source_updated_at=source.updated_at)

        await service._repair_vector_replica(memory_id)
        repaired = await store.get_vector_replica_receipt(operation_id)
        assert repaired == confirmed and calls == 2
        assert await redis.matches_replica(entity="memory", embedding_version=version, point_id=memory_id,
            vector=source.embedding, metadata=memory_vector_replica_metadata(source),
            source_updated_at=source.updated_at)
    finally:
        if index is not None:
            await redis.deactivate_index(entity="memory")
        if redis._client is not None:
            redis_key = redis.prefix("memory", version) + memory_id
            await redis._client.delete(redis_key)
            indexes = await redis._client.execute_command("FT._LIST")
            if redis.index_name("memory", version).encode() in indexes:
                await redis._client.execute_command("FT.DROPINDEX", redis.index_name("memory", version), "DD")
        await redis.close()
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(table, 'vec_replicas')}")
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(table, 'emb_ops')}")
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(table, 'page_ops')}")
            cur.execute(f"DROP TABLE IF EXISTS {table}")


@pytest_asyncio.fixture
async def replica_transaction(memory_backfill):
    if os.getenv("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires real Redis")
    h = memory_backfill
    prefix = "qa:test:" + h.settings.database.postgres_memory_table

    class TransactionRedis(RedisVectorStore):
        def index_name(self, entity, embedding_version):
            return f"{prefix}:index:{embedding_version}"

        def prefix(self, entity, embedding_version):
            return f"{prefix}:doc:{embedding_version}:"

    h.redis = TransactionRedis(h.settings.database.redis_url)
    h.service = MemoryRuntimeService(h.store, vector_store=h.redis)
    index = None
    try:
        await h.redis.connect()
        index = await h.redis.create_index(entity="memory", embedding_version="fixture-v1", dimension=2)
        yield h
    finally:
        if index is not None:
            await h.redis._client.execute_command("FT.DROPINDEX", index, "DD")
        await h.redis.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {h.store._vector_replica_operations.table}")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["intent", "confirmation"])
@pytest.mark.parametrize("mutation", ["receipt", "source"])
async def test_memory_replica_transaction_rejects_drifted_postimage(replica_transaction, boundary, mutation):
    h = replica_transaction
    point = await h.store.write(MemoryWriteRequest(content="fixture transaction source", metadata={
        "embedding": [1., 0.], "embedding_version": "fixture-v1", "environment": "qa",
    }))
    source = await h.store.get_vector_record(point.id)
    target = h.redis.memory_replica_target(source)
    operation_id = memory_vector_replica_operation_id(source, target)
    if boundary == "confirmation":
        await h.store.record_vector_replica_observation(source, target, verified=False)
    before = await h.store.get_vector_replica_receipt(operation_id)
    table = h.store._vector_replica_operations.table
    function = h.settings.database.postgres_memory_table + "_replica_fault"
    event = "INSERT" if boundary == "intent" else "UPDATE"
    if mutation == "receipt":
        timing = "BEFORE"
        body = "NEW.record = jsonb_set(NEW.record,'{target,redis_key}','\"foreign-target\"'::jsonb);"
    else:
        timing = "AFTER"
        body = (f"UPDATE {h.settings.database.postgres_memory_table} "
            "SET metadata=jsonb_set(metadata,'{environment}','\"drifted\"'::jsonb) WHERE id=NEW.memory_id;")
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            h.store._vector_replica_operations.initialize(cur)
            cur.execute(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN {body} RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER memory_replica_fault {timing} {event} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()")
        with pytest.raises((ValueError, RuntimeError)):
            await h.service._repair_vector_replica(point.id)
        assert await h.store.get_vector_record(point.id) == source
        assert await h.store.get_vector_replica_receipt(operation_id) == before
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS memory_replica_fault ON {table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")
