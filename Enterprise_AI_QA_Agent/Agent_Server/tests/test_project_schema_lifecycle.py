"""Original project service with a preinitialized, DML-only PostgreSQL login."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
from fastapi import FastAPI
from psycopg import sql
from psycopg.errors import InsufficientPrivilege
import pytest
import pytest_asyncio
from sqlalchemy.exc import ProgrammingError

from src.application.projects.project_service import ProjectService
from src.api.routes.projects import router
from src.application.projects.project_store import (
    DuplicateGraphScopeError,
    DuplicateProjectKeyError,
    PostgresProjectStore,
)
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.project import ProjectCreateRequest, ProjectRecord, ProjectUpdateRequest
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def project_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    table = "project_schema_" + uuid4().hex[:12]
    admin = p.h.settings.model_copy(deep=True)
    admin.database.postgres_project_table = table
    original = PostgresProjectStore(admin)
    await original.initialize()
    now = datetime.now(timezone.utc)
    project = await original.create(ProjectRecord(
        id=str(uuid4()), project_key="original", name="Original project",
        graph_scope_key="original-graph", created_at=now, updated_at=now))
    runtime = p.settings.model_copy(deep=True)
    runtime.database = runtime.database.model_copy(update={
        "postgres_project_table": table,
        "postgres_preinitialized_components": ["projects"]})
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        store = PostgresProjectStore(runtime)
        yield SimpleNamespace(p=p, admin=admin, settings=runtime, table=table,
            original=original, project=project, store=store, service=ProjectService(store=store))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is not None:
                cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))


def physical_project(h):
    structure = _postgres_schema(h.admin)["tables"].get(h.table)
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (h.table,))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid is not None:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(h.table)))
            rows = [row["value"] for row in cur.fetchall()]
    return oid, structure, hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def drop_unique(h, column):
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT c.conname FROM pg_catalog.pg_constraint c "
            "JOIN pg_catalog.pg_attribute a ON a.attrelid=c.conrelid AND a.attname=%s "
            "WHERE c.conrelid=to_regclass(%s) AND c.contype IN ('p','u') "
            "AND c.conkey=ARRAY[a.attnum]", (column, h.table))
        name = cur.fetchone()["conname"]
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
            sql.Identifier(h.table), sql.Identifier(name)))


@pytest.mark.asyncio
async def test_preinitialized_project_service_preserves_schema_and_original_crud(project_login):
    h = project_login
    before = physical_project(h)
    await h.service.initialize()
    await h.service.initialize()
    assert physical_project(h) == before
    assert await h.service.get(h.project.id) == h.project
    created = await h.service.create(ProjectCreateRequest(
        project_key="runtime-created", name="Runtime project", graph_scope_key="runtime-graph"))
    assert (await h.service.update(created.id, ProjectUpdateRequest(name="Updated project"))).name == "Updated project"
    page = await h.service.list(status=None, query=None, limit=10, offset=0)
    assert page.total == 2 and page.counts.active == 2
    assert (await h.service.archive(created.id)).status == "archived"
    assert (await h.service.list(status="active", query=None, limit=10, offset=0)).total == 1
    with pytest.raises(DuplicateProjectKeyError):
        await h.service.create(ProjectCreateRequest(project_key="original", name="Duplicate key"))
    with pytest.raises(DuplicateGraphScopeError):
        await h.service.create(ProjectCreateRequest(
            project_key="another", name="Duplicate graph", graph_scope_key="original-graph"))
    assert physical_project(h)[:2] == before[:2]
    assert await h.service.get(h.project.id) == h.project
    # Default maintenance initialization remains the same idempotent owner path.
    after = physical_project(h)
    await h.original.initialize()
    assert physical_project(h) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "id", "project_key", "graph_scope_key"])
async def test_preinitialized_projects_reject_missing_contract_without_repair(project_login, damage):
    h = project_login
    if damage in {"missing", "column"}:
        with postgres_connect(h.admin) as conn, conn.cursor() as cur:
            statement = "DROP TABLE {}" if damage == "missing" else "ALTER TABLE {} DROP COLUMN description"
            cur.execute(sql.SQL(statement).format(sql.Identifier(h.table)))
    else:
        drop_unique(h, damage)
    before = physical_project(h)
    with pytest.raises(ValueError, match="preinitialized"):
        await h.service.initialize()
    assert physical_project(h) == before


@pytest.mark.asyncio
async def test_projects_accept_deferrable_uniqueness_without_conflict_inference(project_login):
    h = project_login
    drop_unique(h, "project_key")
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} UNIQUE (project_key) "
            "DEFERRABLE INITIALLY DEFERRED").format(
                sql.Identifier(h.table), sql.Identifier(h.table + "_project_key_key")))
    before = physical_project(h)
    await h.service.initialize()
    assert physical_project(h) == before
    await h.service.create(ProjectCreateRequest(project_key="new-key", name="Deferred unique"))
    with pytest.raises(DuplicateProjectKeyError):
        await h.service.create(ProjectCreateRequest(project_key="original", name="Duplicate at commit"))
    assert (await h.service.list(status=None, query=None, limit=10, offset=0)).total == 2


@pytest.mark.asyncio
async def test_project_insert_permission_error_is_not_translated_to_duplicate_key(project_login):
    h = project_login
    await h.service.initialize()
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("REVOKE INSERT ON {} FROM {}").format(
            sql.Identifier(h.table), sql.Identifier(h.p.role)))
    before = physical_project(h)
    with pytest.raises(ProgrammingError) as denied:
        await h.service.create(ProjectCreateRequest(project_key="no-insert", name="Permission probe"))
    assert isinstance(denied.value.orig, InsufficientPrivilege)
    assert physical_project(h) == before


@pytest.mark.asyncio
async def test_real_project_conflicts_keep_distinct_original_http_contracts(project_login):
    h = project_login
    await h.service.initialize()
    app = FastAPI()
    app.state.project_service = h.service
    app.include_router(router, prefix="/api/v1")
    before = physical_project(h)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
        key = await client.post("/api/v1/projects", json={"project_key": "original", "name": "Duplicate"})
        graph = await client.post("/api/v1/projects", json={
            "project_key": "new-key", "name": "Duplicate graph", "graph_scope_key": "original-graph"})
    assert key.status_code == graph.status_code == 409
    assert key.json()["detail"] == "project_key already exists: original"
    assert graph.json()["detail"] == "graph_scope_key already exists: original-graph"
    assert physical_project(h) == before


def test_projects_preinitialized_component_is_explicitly_configurable():
    configured = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["resource_quotas", "projects"])
    assert configured.model_dump()["postgres_preinitialized_components"] == ["resource_quotas", "projects"]
