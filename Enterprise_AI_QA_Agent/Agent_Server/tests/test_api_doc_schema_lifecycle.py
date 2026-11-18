"""Catalog readiness preserves immutable versions, assets and submission replay."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.documents.api_doc_store import ApiDocConflictError, PostgresApiDocStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.api_docs import ApiDocRecord, ApiDocVersionRecord, ApiDocumentAsset, ApiDocSubmission, ApiDocVersionResult
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def document_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    admin.database.postgres_project_table = "doc_schema_project_" + suffix
    admin.database.postgres_api_doc_table = "doc_schema_" + suffix
    original = PostgresApiDocStore(admin)
    project_id = str(uuid4())
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY)").format(
            sql.Identifier(admin.database.postgres_project_table)))
        cur.execute(sql.SQL("INSERT INTO {} VALUES (%s)").format(
            sql.Identifier(admin.database.postgres_project_table)), (project_id,))
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_project_table = admin.database.postgres_project_table
    runtime.database.postgres_api_doc_table = admin.database.postgres_api_doc_table
    runtime.database.postgres_preinitialized_components = ["api_documents"]
    tables = [original._table, *original.history_tables]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, original=original,
            store=PostgresApiDocStore(runtime), tables=tables, project_id=project_id)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in [*original.history_tables, original._table, admin.database.postgres_project_table]:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def document_version(p, *, previous=None, request_id=None):
    now = datetime.now(timezone.utc)
    version_id = str(uuid4())
    doc_id = previous.id if previous else str(uuid4())
    content = b"schema-original-v2" if previous else b"schema-original-v1"
    asset = ApiDocumentAsset(id=str(uuid4()), version_id=version_id, kind="original", filename="schema.md",
        content_type="text/markdown", size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
        storage_uri=f"rustfs://{p.settings.storage.rustfs_bucket}/schema-intent/{doc_id}/{version_id}/schema.md",
        created_at=now, reason="schema-fixture")
    record = ApiDocRecord(id=doc_id, project_id=p.project_id, title="Schema document", filename=asset.filename,
        storage_uri=asset.storage_uri, original_asset=asset, current_version_id=version_id,
        version_number=previous.version_number + 1 if previous else 1,
        catalog_revision=previous.catalog_revision + 1 if previous else 1,
        uploaded_at=previous.uploaded_at if previous else now, updated_at=now)
    version = ApiDocVersionRecord(id=version_id, document_id=doc_id, version=record.version_number,
        parent_version_id=previous.current_version_id if previous else None, created_at=now, snapshot=record)
    submission = ApiDocSubmission(document_id=doc_id, request_id=request_id or uuid4().hex,
        request_hash=hashlib.sha256(version_id.encode()).hexdigest(),
        result=ApiDocVersionResult(document=record, version=version, created_new=True))
    return record, version, submission


def physical_documents(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in [*p.tables, p.admin_settings.database.postgres_project_table]:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = (oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    return result


@pytest.mark.asyncio
async def test_document_readiness_preserves_original_history_and_runtime_submission_replay(document_login):
    p = document_login
    first, version1, submission1 = document_version(p)
    await p.original.create(first, version=version1, submission=submission1)
    second, version2, submission2 = document_version(p, previous=first)
    await p.original.commit_version(second, version2, submission2, expected_revision=first.catalog_revision)
    before = physical_documents(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_documents(p) == before
    assert await p.store.get(first.id) == second
    assert await p.store.list(project_id=p.project_id) == [second]
    assert await p.store.count_by_project(p.project_id) == 1
    assert await p.store.get_version(first.id, version1.id) == version1
    assert await p.store.list_versions(first.id) == [version2, version1]
    assert set(asset.id for asset in await p.store.list_assets(first.id)) == {
        first.original_asset.id, second.original_asset.id}
    assert await p.store.create(first, version=version1, submission=submission1) == first
    assert await p.store.commit_version(second, version2, submission2, expected_revision=0) == submission2
    assert physical_documents(p) == before, "Request replay rewrote original history"
    conflict = submission1.model_copy(update={"request_hash": "changed"})
    with pytest.raises(ApiDocConflictError):
        await p.store.create(first, version=version1, submission=conflict)
    third, version3, submission3 = document_version(p, previous=second)
    with pytest.raises(ApiDocConflictError):
        await p.store.commit_version(third, version3, submission3, expected_revision=0)
    assert physical_documents(p) == before
    assert await p.store.commit_version(third, version3, submission3,
        expected_revision=second.catalog_revision) == submission3
    assert await p.store.get_version(first.id, version1.id) == version1
    assert await p.store.get_submission(first.id, submission1.request_id) == submission1
    assert await p.store.get_version(str(uuid4()), version1.id) is None
    after = physical_documents(p)
    await p.store.initialize()
    assert physical_documents(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,damage", [
    (kind, damage) for kind in ("catalog", "versions", "assets", "submissions")
    for damage in ("missing", "column", "key")
])
async def test_document_missing_schema_contract_is_not_repaired(document_login, kind, damage):
    p = document_login
    table = p.original._table + ("" if kind == "catalog" else "_" + kind)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {} CASCADE").format(sql.Identifier(table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN record").format(sql.Identifier(table)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {} CASCADE").format(
                sql.Identifier(table), sql.Identifier(name)))
    before = physical_documents(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_documents(p) == before


@pytest.mark.asyncio
async def test_document_version_number_uniqueness_is_required_without_repair(document_login):
    p = document_login
    table = p.original._table + "_versions"
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='u'", (table,))
        name = cur.fetchone()["conname"]
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_documents(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_documents(p) == before


def test_api_documents_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["api_documents"])
    assert config.postgres_preinitialized_components == ["api_documents"]
