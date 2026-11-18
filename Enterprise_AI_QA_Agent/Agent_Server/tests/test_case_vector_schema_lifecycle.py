"""Prepared case vectors keep complete values and authoritative active sources."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_test_case_embedding_store import (
    PostgresTestCaseEmbeddingStore, TestCaseEmbeddingWrite as VectorWrite,
)
from tests.test_case_schema_lifecycle import (
    case_login, captured_draft, physical_cases,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def vector_login(case_login):
    p = case_login
    table = "case_vector_" + uuid4().hex[:16]
    admin, runtime = p.admin_settings, p.settings
    admin.database.postgres_test_case_embedding_table = table
    runtime.database.postgres_test_case_embedding_table = table
    runtime.database.postgres_preinitialized_components = ["test_cases", "case_vectors"]
    original = PostgresTestCaseEmbeddingStore(admin)
    await original.initialize()
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.p.role)))
        yield SimpleNamespace(base=p, admin_settings=admin, settings=runtime, table=table,
            original=original, store=PostgresTestCaseEmbeddingStore(runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_vectors(p):
    result = physical_cases(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT oid,relfilenode FROM pg_class WHERE oid=to_regclass(%s)", (p.table,))
        identity = cur.fetchone()
        rows, indexes = [], []
        if identity:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
            cur.execute("SELECT c.relname,c.oid,c.relfilenode FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid "
                "WHERE i.indrelid=to_regclass(%s) ORDER BY c.relname", (p.table,))
            indexes = list(cur.fetchall())
    result[p.table] = identity, schema.get(p.table), indexes, hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


def vector_write(case, version, *, dimension=4096, embedding_version="schema-4096"):
    return VectorWrite(case_id=case.id, case_version_id=version.id, project_id=case.project_id,
        content=json.dumps(version.content_json, ensure_ascii=False), content_hash=version.content_hash,
        embedding=[1.0] + [0.0] * (dimension - 1), embedding_model_key="fixture",
        embedding_provider="fixture", embedding_model_id="fixture", embedding_version=embedding_version,
        embedding_dimension=dimension, environment="qa", mode_key="api_testing")


async def active_source(p, *, project=None):
    case, version = await p.base.original.create(*captured_draft(p.base, project=project))
    now = datetime.now(timezone.utc)
    await p.base.original.transition_version_review(case.id, version.id, "submitted", now)
    case = await p.base.original.transition_version_review(case.id, version.id, "activated", now)
    return case, version


@pytest.mark.asyncio
async def test_case_vector_readiness_preserves_indexes_complete_values_and_active_version_filters(vector_login):
    p = vector_login
    case, v1 = await active_source(p)
    _, v2 = await p.base.original.append_version(case.id, v1.model_copy(update={"id": str(uuid4())}))
    other, other_version = await active_source(p, project=p.base.projects[1])
    for record in (vector_write(case, v1), vector_write(case, v2, dimension=2, embedding_version="schema-2"),
        vector_write(other, other_version)):
        assert await p.original.upsert(record) == 1
    before = physical_vectors(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_vector", (p.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_vectors(p) == before
    assert await p.store.vector_inventory("schema-4096") == {4096: 2}
    assert await p.store.vector_inventory("schema-2") == {}
    records = await p.store.list_vector_records("schema-4096")
    assert {record.id for record in records} == {v1.id, other_version.id}
    assert all(record.embedding == [1.0] + [0.0] * 4095 for record in records)
    hits = await p.store.search(project_id=case.project_id, query_vector=[1.0] + [0.0] * 4095,
        embedding_version="schema-4096", top_k=5, candidate_multiplier=4, environment="qa", mode_key="api_testing")
    assert [hit.version.id for hit in hits] == [v1.id]
    assert hits[0].version == v1 and hits[0].score == pytest.approx(1)
    assert await p.store.search_candidates(project_id=case.project_id, query_vector=[1.0, 0.0],
        embedding_version="schema-2", case_version_ids=[v2.id], top_k=5) == []
    now = datetime.now(timezone.utc)
    await p.base.store.transition_version_review(case.id, v2.id, "submitted", now)
    await p.base.store.transition_version_review(case.id, v2.id, "activated", now)
    assert await p.store.vector_inventory("schema-2") == {2: 1}
    assert {record.id for record in await p.store.list_vector_records("schema-4096")} == {other_version.id}
    assert await p.store.search(project_id=case.project_id, query_vector=[1.0] + [0.0] * 4095,
        embedding_version="schema-4096", top_k=5, candidate_multiplier=4) == []
    after = physical_vectors(p)
    await p.store.initialize()
    assert physical_vectors(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "embedding", "content_hash", "embedding_dimension", "key", "deferred"])
async def test_case_vector_missing_schema_contract_is_not_repaired(vector_login, damage):
    p = vector_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"embedding", "content_hash", "embedding_dimension"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (case_version_id,embedding_version) DEFERRABLE").format(
                    sql.Identifier(p.table)))
    before = physical_vectors(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_vectors(p) == before


def test_case_vectors_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_vectors"])
    assert config.postgres_preinitialized_components == ["case_vectors"]
