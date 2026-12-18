"""PostgreSQL + Redis retrieval with distinct loopback and provider evidence.

Real embedding calls require separate process-level authorization.
"""
import os
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock

import pytest
from psycopg.errors import UndefinedTable
from sqlalchemy.exc import ProgrammingError

from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.application.context.memory_vector_rebuild_service import MemoryVectorRebuildService
from src.containers import AppContainer
from src.core.config import get_settings
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
from src.schemas.memory import MemorySearchRequest, MemoryWriteRequest
from tests.live_postgres_config import LivePostgresTestConfig
from tests.test_embedding_runtime_cache import _FakeRedis
from tests.test_embedding_sdk_attempts import embedding_endpoint


live_stores = pytest.mark.skipif(
    not LivePostgresTestConfig().run_live_postgres_tests or os.getenv("RUN_LIVE_REDIS_VECTOR_TESTS") != "1",
    reason="requires isolated PostgreSQL and explicit Redis vector tests on DB0",
)


@live_stores
@pytest.mark.asyncio
async def test_inactive_replica_propagates_one_real_missing_table_error(caplog):
    suffix = uuid4().hex[:12]
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_memory_table = f"missing_mem_{suffix}"
    store = PostgresVectorMemoryStore(settings)
    store.search = AsyncMock(wraps=store.search)

    class InactiveRedis(RedisVectorStore):
        def active_key(self, entity):
            return f"qa:test:{suffix}:active:{entity}"

    redis = InactiveRedis(settings.database.redis_url)
    try:
        await redis.connect()
        assert await redis.get_active_version(entity="memory") is None
        request = MemorySearchRequest(query="fixture", metadata_filters={
            "__query_embedding": [1., 0.], "__embedding_version": "missing-v1"})
        with pytest.raises(ProgrammingError) as raised:
            await MemoryRuntimeService(store, vector_store=redis)._search_memory(request)
        assert isinstance(raised.value.orig, UndefinedTable)
        assert settings.database.postgres_memory_table in str(raised.value)
        store.search.assert_awaited_once_with(request)
        assert not any(getattr(record, "reason", None) == "redis_unavailable" for record in caplog.records)
    finally:
        await redis.close()


@pytest.mark.skipif(os.getenv("RUN_LIVE_MEMORY_EMBEDDING_PROVIDER") != "1",
                    reason="requires separately authorized RUN_LIVE_MEMORY_EMBEDDING_PROVIDER=1")
@live_stores
@pytest.mark.asyncio
async def test_live_authoritative_retrieval_and_redis_outage():
    embedding = AppContainer().embedding_runtime_service()
    try:
        await _verify_authoritative_retrieval(embedding)
    finally:
        await embedding.close()


@live_stores
@pytest.mark.asyncio
async def test_index_created_before_ack_loss_is_removed(monkeypatch):
    created = []
    original = RedisVectorStore.create_index

    async def lose_ack(store, **kwargs):
        created.append(await original(store, **kwargs))
        raise ConnectionError("fixture index acknowledgement lost")

    monkeypatch.setattr(RedisVectorStore, "create_index", lose_ack)
    with pytest.raises(ConnectionError, match="fixture index acknowledgement lost"):
        await _loopback_retrieval()
    index, = created
    observer = RedisVectorStore(get_settings().database.redis_url)
    try:
        await observer.connect()
        indexes = await observer._client.execute_command("FT._LIST")
        if index.encode() in indexes:
            # No document was written. Remove only the empty fixture index on red.
            await observer._client.execute_command("FT.DROPINDEX", index)
            pytest.fail("Owned index survived a lost FT.CREATE acknowledgement")
    finally:
        await observer.close()


@live_stores
@pytest.mark.asyncio
async def test_loopback_sdk_authoritative_retrieval_and_redis_outage():
    await _loopback_retrieval()


async def _loopback_retrieval():
    # Keep the embedding response cache private. The vector index itself is real.
    with embedding_endpoint("openai", outcome=200) as endpoint:
        embedding = EmbeddingRuntimeService(settings=get_settings(), redis_client=_FakeRedis(),
            model_config_store=SimpleNamespace(get_for_application=lambda _: endpoint.config))
        try:
            await _verify_authoritative_retrieval(embedding)
        finally:
            await embedding.close()
        # One uncached seed, then a single cached query shared by all public reads.
        assert endpoint.requests == [{"path": "/v1/embeddings", "body": {
            "model": "fixture-embedding", "input": ["login verification evidence"],
            "encoding_format": "float"}}] * 2


async def _verify_authoritative_retrieval(embedding):
    suffix = uuid4().hex[:12]
    table = f"test_mem_{suffix}"
    base = get_settings()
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
    index = None
    try:
        await store.initialize()
        await redis.connect()
        result = await embedding.embed_texts(["login verification evidence"], use_cache=False)
        vector, version = result.vectors[0], result.embedding_version
        assert version and len(vector) == result.stored_dimension
        # Keep ownership across a lost create ACK and the intentional drop/rebuild.
        target = redis.index_name("memory", version)
        assert target.encode() not in await redis._client.execute_command("FT._LIST")
        index = target
        assert await redis.create_index(entity="memory", embedding_version=version, dimension=len(vector)) == index
        await redis.activate_index(
            entity="memory", embedding_version=version, dimension=len(vector),
        )
        service = MemoryRuntimeService(store, top_k=2, embedding_runtime_service=embedding, vector_store=redis)
        metadata = {"embedding": vector, "embedding_version": version,
                    "embedding_dimension": len(vector), "project_id": "project-a", "environment": "qa",
                    "mode_key": "security_testing"}

        async def write(identifier, **overrides):
            request = MemoryWriteRequest(
                content="login verification evidence", session_id="session-a", scope="session",
                tags=["browser"],
                metadata={**metadata, "memory_id": identifier},
            ).model_copy(update=overrides)
            return await service._write_point(request)

        for i in range(12):
            await write(f"valid-{i}")
        await write("other-session", session_id="session-b")
        await write("other-scope", scope="global")
        await write("other-kind", kind="observation")
        await write("other-tag", tags=["docker"])
        await write("stale", stale=True)
        await write("foreign", metadata={**metadata, "memory_id": "foreign", "project_id": "project-b"})
        # Emulate stale/incorrect Redis metadata, not authoritative database state.
        await redis._client.hset(redis.prefix("memory", version) + "stale", mapping={"status": "active"})
        await redis._client.hset(redis.prefix("memory", version) + "foreign", mapping={"project_id": "project-a"})
        # Old embeddings and mixed dimensions exist only in PostgreSQL.
        wrong_dimension = [1., 0., 0.] if len(vector) == 2 else [1., 0.]
        for identifier, alternate_vector, alternate_version in (
            ("old-model", vector, "old-version"),
            ("wrong-dimension", wrong_dimension, version),
        ):
            await store.write(MemoryWriteRequest(
                content="login verification evidence", session_id="session-a",
                metadata={**metadata, "memory_id": identifier, "embedding": alternate_vector,
                          "embedding_dimension": len(alternate_vector), "embedding_version": alternate_version},
            ))

        filters = {"project_id": "project-a", "environment": "qa",
                   "__query_embedding": vector, "__embedding_version": version}
        request = MemorySearchRequest(query="login verification evidence", session_id="session-a",
                                      scopes=["session"], kinds=["episodic"], tags=["browser"],
                                      top_k=2, day_window=0, metadata_filters=filters)
        candidates = await redis.search(entity="memory", embedding_version=version, vector=vector,
                                        top_k=40, filters={"project_id": "project-a", "environment": "qa"})
        assert len(candidates) > 10  # RETURN/LIMIT contract
        store.search = AsyncMock(wraps=store.search)
        hits = await service._search_memory(request)
        assert len(hits) == 2 and all(hit.id.startswith("valid-") for hit in hits)
        store.search.assert_not_awaited()

        # Explicit candidate hydration cannot leak stale/session/project/version rows.
        restricted = request.model_copy(update={"metadata_filters": {
            **filters, "embedding_version": version, "embedding_dimension": len(vector),
        }})
        ids = ["stale", "foreign", "other-session", "other-scope", "other-kind", "other-tag",
               "old-model", "wrong-dimension", "valid-0"]
        assert [p.id for p in await store.search_candidates(restricted, ids)] == ["valid-0"]

        public_healthy = await service.retrieve_for_turn(
            "session-a", "trace-a", "login verification evidence",
            {"project_id": "project-a", "environment": "qa", "mode_key": "security_testing"},
        )
        assert public_healthy.hits
        assert all(p.session_id == "session-a" and p.metadata["project_id"] == "project-a"
                   for p in public_healthy.hits)
        store.search.assert_not_awaited()  # public entry used Redis IDs + DB hydration

        actual_search = redis.search
        redis.search = AsyncMock(side_effect=ConnectionError("simulated Redis outage"))
        fallback = await service._search_memory(request)
        assert len(fallback) == 2 and all(hit.id.startswith("valid-") for hit in fallback)
        store.search.assert_awaited_once()
        # Public Agent-facing retrieval also continues while Redis is unavailable.
        public_result = await service.retrieve_for_turn(
            "session-a", "trace-a", "login verification evidence",
            {"project_id": "project-a", "environment": "qa", "mode_key": "security_testing"},
        )
        assert public_result.hits and all(p.session_id == "session-a" and not p.stale
                                         and p.metadata["project_id"] == "project-a"
                                         for p in public_result.hits)
        wrong_environment = await service.retrieve_for_turn(
            "session-a", "trace-a", "login verification evidence",
            {"project_id": "project-a", "environment": "production", "mode_key": "security_testing"},
        )
        assert not wrong_environment.hits
        redis.search = actual_search
        await redis._client.execute_command("FT.DROPINDEX", index, "DD")
        missing_index = await service._search_memory(request)
        assert len(missing_index) == 2 and all(hit.id.startswith("valid-") for hit in missing_index)

        recovery = MemoryVectorRebuildService(store, redis, batch_size=3)
        with pytest.raises(ValueError, match="inconsistent dimensions"):
            await recovery.rebuild(version, execute=True)
        # Remove only this test's deliberately corrupt vector fixture.
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DELETE FROM {table} WHERE id = %s", ("wrong-dimension",))
        preview = await recovery.rebuild(version)
        assert preview.source_count == 18 and preview.dimension == len(vector)
        restored = await recovery.rebuild(version, execute=True, activate=True)
        assert restored.replicated == 18 and restored.status == "activated"
        assert (await recovery.rebuild(version, execute=True)).replicated == 18
        with pytest.raises(ValueError, match="contract"):
            await redis.create_index(entity="memory", embedding_version=version, dimension=len(vector) + 1)
        with pytest.raises(ValueError, match="contract"):
            await redis.upsert(entity="memory", embedding_version=version, point_id="reject", vector=wrong_dimension)
        assert not await redis._client.exists(redis.prefix("memory", version) + "reject")
        store.search.reset_mock()
        rebuilt_hits = await service._search_memory(request)
        assert len(rebuilt_hits) == 2 and all(p.id.startswith("valid-") for p in rebuilt_hits)
        store.search.assert_not_awaited()
        print(f"live_memory_retrieval dimension={len(vector)} candidates={len(candidates)} "
              f"hydration=passed outage=passed missing_index=passed restored={restored.replicated} "
              "retry=passed dimension_mismatch=blocked")
    finally:
        if index is not None:
            await redis.deactivate_index(entity="memory")
            if index.encode() in await redis._client.execute_command("FT._LIST"):
                await redis._client.execute_command("FT.DROPINDEX", index, "DD")
            assert index.encode() not in await redis._client.execute_command("FT._LIST")
            assert not [key async for key in redis._client.scan_iter(match=f"qa:test:{suffix}:*")]
        await redis.close()
        # Remove only the source and its per-source write journal, never shared tables.
        journal = derived_postgres_table(table, "vec_replicas")
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {journal}")
                cur.execute(f"DROP TABLE IF EXISTS {table}")
                cur.execute("SELECT to_regclass(%s) AS remaining", (store._vector_replica_operations.table,))
                assert cur.fetchone()["remaining"] is None
