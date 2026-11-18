"""Runtime Memory readiness preserves mixed dimensions and existing indexes."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.schemas.memory import MemorySearchRequest, MemoryWriteRequest
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def memory_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    table = "memory_schema_" + uuid4().hex[:16]
    admin.database.postgres_memory_table = table
    original = PostgresVectorMemoryStore(admin)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_memory_table = table
    runtime.database.postgres_preinitialized_components = ["memory"]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, table=table,
            original=original, store=PostgresVectorMemoryStore(runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_memory(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT oid,relfilenode FROM pg_class WHERE oid=to_regclass(%s)", (p.table,))
        identity = cur.fetchone()
        rows, indexes = [], []
        if identity:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
            cur.execute("SELECT c.relname,c.oid,c.relfilenode FROM pg_index i "
                "JOIN pg_class c ON c.oid=i.indexrelid WHERE i.indrelid=to_regclass(%s) ORDER BY c.relname", (p.table,))
            indexes = list(cur.fetchall())
    return identity, schema.get(p.table), indexes, hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.asyncio
async def test_memory_readiness_preserves_mixed_dimensions_indexes_and_original_writes(memory_login):
    p = memory_login
    large_vector = [1.0] + [0.0] * 4095
    large = await p.original.write(MemoryWriteRequest(content="large vector original", scope="global",
        metadata={"embedding": large_vector, "embedding_version": "fixture-large", "retained": True}))
    small = await p.original.write(MemoryWriteRequest(content="small vector original", scope="global",
        metadata={"embedding": [1.0, 0.0, 0.0], "embedding_version": "fixture-small"}))
    plain = await p.original.write(MemoryWriteRequest(content="unembedded original", scope="global", stale=True))
    # pgvector 0.8.6 README: mixed-dimensional vector columns use partial
    # expression indexes. The original automatic initializer drops this name.
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE INDEX {} ON {} USING hnsw ((embedding::vector(3)) vector_cosine_ops) "
            "WHERE vector_dims(embedding)=3").format(
                sql.Identifier("idx_" + p.table + "_embedding"), sql.Identifier(p.table)))
    original_large = await p.original.get_vector_record(large.id)
    original_small = await p.original.get_vector_record(small.id)
    before = physical_memory(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_memory", (p.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_memory(p) == before
    assert await p.store.get_vector_record(large.id) == original_large
    assert await p.store.get_vector_record(small.id) == original_small
    assert await p.store.get_vector_record(plain.id) is None
    assert await p.store.vector_inventory("fixture-large") == {4096: 1}
    assert await p.store.vector_inventory("fixture-small") == {3: 1}
    hits = await p.store.search(MemorySearchRequest(query="large vector", scope="global",
        metadata_filters={"__query_embedding": large_vector, "__embedding_version": "fixture-large"}))
    assert [hit.id for hit in hits] == [large.id]
    all_points = await p.store.list_points(MemorySearchRequest(query="", scope="global", include_stale=True))
    assert {point.id for point in all_points} == {large.id, small.id, plain.id}
    await p.store.write(MemoryWriteRequest(content="operator-edited large", scope="global",
        metadata={"memory_id": large.id, "embedding_version": "fixture-large", "retained": True}))
    updated = await p.store.get_vector_record(large.id)
    assert updated.embedding == original_large.embedding
    assert updated.updated_at > original_large.updated_at
    fresh = await p.store.write(MemoryWriteRequest(content="runtime two-dimensional vector", scope="global",
        metadata={"embedding": [0.0, 1.0], "embedding_version": "fixture-new"}))
    assert await p.store.vector_inventory("fixture-new") == {2: 1}
    assert (await p.store.get_vector_record(fresh.id)).embedding == [0.0, 1.0]
    after = physical_memory(p)
    await p.store.initialize()
    assert physical_memory(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", [
    "missing", "embedding", "metadata", "mode_key", "key", "deferred", "fixed_vector", "text_embedding",
])
async def test_memory_incompatible_schema_is_rejected_without_repair(memory_login, damage):
    p = memory_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"embedding", "metadata", "mode_key"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table), sql.Identifier(damage)))
        elif damage in {"fixed_vector", "text_embedding"}:
            target = sql.SQL("vector(3)") if damage == "fixed_vector" else sql.SQL("text")
            cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN embedding TYPE {} USING embedding::{}").format(
                sql.Identifier(p.table), target, target))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (id) DEFERRABLE").format(sql.Identifier(p.table)))
    before = physical_memory(p)
    with pytest.raises(ValueError, match="preinitialized|maintenance"):
        await p.store.initialize()
    assert physical_memory(p) == before


def test_memory_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["memory"])
    assert config.postgres_preinitialized_components == ["memory"]
