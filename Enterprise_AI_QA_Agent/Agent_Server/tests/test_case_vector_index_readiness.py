"""Runtime ANN preparation checks the maintained original index before UPSERT."""
from __future__ import annotations

import json

from psycopg import sql
import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import postgres_engine
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore
from tests.test_case_vector_schema_lifecycle import (
    vector_login, active_source, vector_write, physical_vectors, case_login, captured_draft, physical_cases,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_case_embedding_application import (
    case_vector_job, embedding_job, prepared_application, vector_rows, embedding_endpoint,
)
from src.schemas.framework_approval import approval_value_hash


def maintained_index(p):
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT c.relname,c.oid,pg_get_indexdef(i.indexrelid,1,true) AS expression,"
            "pg_get_expr(i.indpred,i.indrelid,true) AS predicate,o.opcname,a.amname "
            "FROM pg_index i JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_am a ON a.oid=c.relam "
            "JOIN pg_opclass o ON o.oid=i.indclass[0] WHERE i.indrelid=to_regclass(%s) AND a.amname='hnsw'",
            (p.table,))
        index, = cur.fetchall()
    return dict(index)


@pytest.mark.asyncio
@pytest.mark.parametrize("dimension", [2, 3000, 4096])
async def test_runtime_ann_write_uses_maintained_vector_halfvec_binary_indexes(vector_login, tmp_path, dimension):
    p = vector_login
    case, version = await active_source(p)
    record = vector_write(case, version, dimension=dimension, embedding_version="schema-ann")
    await p.original.upsert(record)
    index = maintained_index(p)
    (tmp_path / "ann-catalog.json").write_text(json.dumps(index), encoding="utf-8")
    before = physical_vectors(p)
    await p.store.initialize()
    assert await p.store.upsert(record) == 1
    assert await p.store.upsert(record) == 1
    assert await PostgresTestCaseEmbeddingStore(p.settings).upsert(record) == 1
    after = physical_vectors(p)
    assert {k: v for k, v in after.items() if k != p.table} == {k: v for k, v in before.items() if k != p.table}
    assert after[p.table][:3] == before[p.table][:3]
    assert maintained_index(p) == index
    assert (await p.store.list_vector_records("schema-ann"))[0].embedding == record.embedding
    assert p.store._prepared_ann_indexes == {("schema-ann", dimension)}
    hits = await p.store.search(project_id=case.project_id, query_vector=record.embedding,
        embedding_version="schema-ann", top_k=1, candidate_multiplier=4)
    assert hits[0].version.id == version.id and hits[0].score == pytest.approx(1)


@pytest.mark.asyncio
@pytest.mark.parametrize("rename", [False, True])
async def test_runtime_ann_empty_or_renamed_maintained_index_accepts_first_insert(vector_login, rename):
    p = vector_login
    case, version = await active_source(p)
    record = vector_write(case, version, dimension=2, embedding_version="schema-ann")
    p.original._prepare_ann_index_sync("schema-ann", 2)
    index = maintained_index(p)
    if rename:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER INDEX {} RENAME TO {}").format(
                sql.Identifier(index["relname"]), sql.Identifier(index["relname"] + "_renamed")))
        index = maintained_index(p)
    before = physical_vectors(p)
    assert await p.store.upsert(record) == 1
    assert physical_vectors(p)[p.table][:3] == before[p.table][:3]
    assert maintained_index(p) == index
    assert (await p.store.list_vector_records("schema-ann"))[0].id == version.id


@pytest.mark.asyncio
async def test_runtime_ann_upsert_commits_original_application_proof_with_restricted_login(
    restricted_checkpoint_login, case_vector_job,
):
    p, h = restricted_checkpoint_login, case_vector_job
    assert h.settings.database.postgres_host == p.settings.database.postgres_host
    assert h.settings.database.postgres_port == p.settings.database.postgres_port
    tables = (h.vectors._case_table, h.vectors._version_table, h.vectors._table, h.jobs._table)
    runtime = h.settings.model_copy(deep=True)
    runtime.database.postgres_user = p.settings.database.postgres_user
    runtime.database.postgres_password = p.settings.database.postgres_password
    runtime.database.postgres_preinitialized_components = ["case_vectors"]
    try:
        # Original effect fixture and restored checkpoint fixture use different
        # databases on this server. Only this random role and four owned tables
        # receive grants here; revoke them before the role fixture tears down.
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(h.settings.database.postgres_database), sql.Identifier(p.role)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(sql.Identifier(p.role)))
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.SQL(",").join(sql.Identifier(table) for table in tables), sql.Identifier(p.role)))
        with postgres_connect(runtime) as conn, conn.cursor() as cur:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_vector", (h.vectors._table,))
            assert not any(cur.fetchone().values())
        with embedding_endpoint("openai", outcome=200) as endpoint:
            execution, record = await prepared_application(h, endpoint)
            h.vectors._prepare_ann_index_sync(record.embedding_version, record.embedding_dimension)
            store = PostgresTestCaseEmbeddingStore(runtime)
            await store.initialize()
            assert await store.upsert(record, execution=execution) == 1
            rows = vector_rows(h)
            job = await h.jobs.get(h.payload["task_id"])
            assert len(rows) == 1
            assert job.vector_application.row_sha256 == approval_value_hash(rows[0]["record"])
            assert job.vector_application.operation_id == job.provider_operation.operation_id
            assert len(endpoint.requests) == 1
            before = (job, rows)
            assert await store.upsert(record, execution=execution) == 0
            assert (await h.jobs.get(h.payload["task_id"]), vector_rows(h)) == before
            assert len(endpoint.requests) == 1
    finally:
        postgres_engine(runtime).dispose()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                sql.SQL(",").join(sql.Identifier(table) for table in tables), sql.Identifier(p.role)))
            cur.execute(sql.SQL("REVOKE USAGE ON SCHEMA public FROM {}").format(sql.Identifier(p.role)))
            cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM {}").format(
                sql.Identifier(h.settings.database.postgres_database), sql.Identifier(p.role)))


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "btree", "expression", "operator", "dimension", "version"])
async def test_runtime_ann_rejects_unmaintained_index_without_row_write_or_cache_poison(vector_login, damage):
    p = vector_login
    case, version = await active_source(p)
    record = vector_write(case, version, dimension=2, embedding_version="schema-ann")
    await p.original.upsert(record)
    index = maintained_index(p)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(index["relname"])))
        if damage == "btree":
            cur.execute(sql.SQL("CREATE INDEX {} ON {} (embedding_version)").format(
                sql.Identifier(index["relname"]), sql.Identifier(p.table)))
        elif damage != "missing":
            expression, operator = ("(embedding::halfvec(2))", "halfvec_cosine_ops") if damage == "expression" else (
                "(embedding::vector(2))", "vector_l2_ops" if damage == "operator" else "vector_cosine_ops")
            dimension = 3 if damage == "dimension" else 2
            embedding_version = "different-version" if damage == "version" else "schema-ann"
            cur.execute(sql.SQL("CREATE INDEX {} ON {} USING hnsw ({} {}) "
                "WHERE embedding_version={} AND embedding_dimension={}").format(
                    sql.Identifier(index["relname"]), sql.Identifier(p.table), sql.SQL(expression), sql.SQL(operator),
                    sql.Literal(embedding_version), sql.Literal(dimension)))
    before = physical_vectors(p)
    with pytest.raises(ValueError, match="preinitialized|maintenance"):
        await p.store.upsert(record)
    assert physical_vectors(p) == before
    assert p.store._prepared_ann_indexes == set()
    # Repair only this fixture-owned index via the original maintenance path.
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP INDEX IF EXISTS {}").format(sql.Identifier(index["relname"])))
    maintenance = PostgresTestCaseEmbeddingStore(p.admin_settings)
    maintenance._prepare_ann_index_sync("schema-ann", 2)
    repaired = maintained_index(p)
    assert await p.store.upsert(record) == 1
    assert maintained_index(p) == repaired
    assert p.store._prepared_ann_indexes == {("schema-ann", 2)}
