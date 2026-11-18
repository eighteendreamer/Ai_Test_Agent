"""Runtime schema readiness preserves quotas without maintenance ownership."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
from psycopg.errors import LockNotAvailable, QueryCanceled
from pydantic import ValidationError
import pytest
import pytest_asyncio
from sqlalchemy.exc import OperationalError

from src.application.projects.project_store import PostgresProjectStore
from src.application.resources.resource_quota_service import ResourceQuotaService
from src.infrastructure.postgres_identifiers import postgres_relation_sql
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.resource_quota_store import ResourceQuotaStore
from src.schemas.project import ProjectRecord
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def quota_login(restricted_checkpoint_login, request):
    p = restricted_checkpoint_login
    suffix = uuid4().hex[:12]
    name = f"Quota.{suffix}" if getattr(request, "param", "plain") == "quoted" else f"quota_schema_{suffix}"
    table = postgres_relation_sql(("public", name))
    admin = p.h.settings.model_copy(deep=True)
    admin.database.postgres_resource_quota_table = table
    runtime = p.settings.model_copy(deep=True)
    runtime.database = runtime.database.model_copy(update={
        "postgres_resource_quota_table": table, "postgres_preinitialized_components": ["resource_quotas"]})
    original = ResourceQuotaStore(admin)
    await original.initialize()
    now = datetime.now(timezone.utc)
    project = await PostgresProjectStore(admin).create(ProjectRecord(
        id=str(uuid4()), project_key="schema-" + suffix, name="Schema lifecycle fixture",
        created_at=now, updated_at=now))
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.SQL(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin=admin, settings=runtime, table=table, name=name,
            original=original, store=ResourceQuotaStore(runtime), project_id=project.id)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is not None:
                cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(sql.SQL(table), sql.Identifier(p.role)))


def physical_quota(h):
    structure = _postgres_schema(h.admin)["tables"].get(h.name)
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (h.table,))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid is not None:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.SQL(h.table)))
            rows = [row["value"] for row in cur.fetchall()]
    return oid, structure, hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("quota_login", ["plain", "quoted"], indirect=True)
async def test_runtime_quota_readiness_preserves_rows_and_applies_real_redis_limits(quota_login):
    h = quota_login
    await h.original.upsert(h.project_id, "agent", 2)
    await h.original.upsert(h.project_id, "browser", 3)
    before = physical_quota(h)
    await h.store.initialize()
    assert physical_quota(h) == before
    service = ResourceQuotaService(h.store, h.p.h.resources)
    await service.initialize()
    assert physical_quota(h) == before
    limits = await h.p.h.resources.quota_limits()
    assert limits[f"project_resource_type:{h.project_id}:agent"] == 2
    assert limits[f"project_resource_type:{h.project_id}:browser"] == 3
    assert limits[f"project:{h.project_id}"] == 0
    updated = await service.upsert(h.project_id, "agent", 4)
    assert updated.limit == 4
    assert (await h.p.h.resources.quota_limits())[f"project_resource_type:{h.project_id}:agent"] == 4
    assert {row.resource_type: row.limit for row in await service.list_project(h.project_id)} == {
        "agent": 4, "browser": 3}
    assert physical_quota(h)[0:2] == before[0:2], "Runtime changed the original table or indexes"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "unique", "partial", "deferrable"])
async def test_runtime_quota_rejects_missing_contract_without_schema_repair(quota_login, damage):
    h = quota_login
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.SQL(h.table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN quota_limit").format(sql.SQL(h.table)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (h.table,))
            primary = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.SQL(h.table), sql.Identifier(primary)))
            if damage == "partial":
                cur.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (scope,scope_id,resource_type) WHERE scope='project'").format(
                    sql.Identifier("partial_" + uuid4().hex[:12]), sql.SQL(h.table)))
            elif damage == "deferrable":
                cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} UNIQUE (scope,scope_id,resource_type) DEFERRABLE").format(
                    sql.SQL(h.table), sql.Identifier("deferred_" + uuid4().hex[:12])))
    before = physical_quota(h)
    with pytest.raises(ValueError, match="preinitialized"):
        await h.store.initialize()
    assert physical_quota(h) == before


@pytest.mark.asyncio
async def test_runtime_quota_accepts_equivalent_unique_key_order_and_included_columns(quota_login):
    h = quota_login
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (h.table,))
        primary = cur.fetchone()["conname"]
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.SQL(h.table), sql.Identifier(primary)))
        cur.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (resource_type,scope_id,scope) INCLUDE (updated_at)").format(
            sql.Identifier("equivalent_" + uuid4().hex[:12]), sql.SQL(h.table)))
    before = physical_quota(h)
    await h.store.initialize()
    assert physical_quota(h) == before
    await h.store.upsert(h.project_id, "agent", 1)
    updated = await h.store.upsert(h.project_id, "agent", 2)
    assert updated.limit == 2 and len(await h.store.list_project(h.project_id)) == 1


@pytest.mark.asyncio
async def test_runtime_quota_schema_verification_is_bounded_by_existing_lock(quota_login):
    h = quota_login
    h.settings.database = h.settings.database.model_copy(update={"postgres_schema_check_timeout_ms": 100})
    h.store = ResourceQuotaStore(h.settings)
    before = physical_quota(h)
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(sql.SQL(h.table)))
        with pytest.raises(OperationalError) as failure:
            await h.store.initialize()
        assert isinstance(failure.value.orig, (LockNotAvailable, QueryCanceled))
    assert physical_quota(h) == before


def test_postgres_schema_configuration_defaults_and_explicit_runtime_mode():
    from src.core.config import DatabaseConfig

    automatic = DatabaseConfig(redis_url="redis://127.0.0.1:1/0")
    assert automatic.postgres_preinitialized_components == [] and automatic.postgres_schema_check_timeout_ms > 0
    configured = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["resource_quotas"],
        postgres_schema_check_timeout_ms=250)
    assert configured.model_dump()["postgres_preinitialized_components"] == ["resource_quotas"]
    assert configured.postgres_schema_check_timeout_ms == 250
    with pytest.raises(ValidationError):
        DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["unknown_store"])
