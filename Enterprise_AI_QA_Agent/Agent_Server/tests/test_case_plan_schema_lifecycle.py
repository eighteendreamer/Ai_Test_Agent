"""Prepared plan catalogs keep frozen decisions and project-scoped replay."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.test_cases.planning_store import PostgresCasePlanStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema
from tests.test_case_plan_run_creation import planned


@pytest_asyncio.fixture
async def plan_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    admin.database.postgres_case_plan_table = "plan_schema_" + suffix
    admin.database.postgres_project_table = "plan_project_" + suffix
    table, projects = admin.database.postgres_case_plan_table, admin.database.postgres_project_table
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY)").format(sql.Identifier(projects)))
    original = PostgresCasePlanStore(admin)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_case_plan_table = table
    runtime.database.postgres_project_table = projects
    runtime.database.postgres_preinitialized_components = ["case_plans"]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, tables=[table, projects],
            table=table, original=original, store=PostgresCasePlanStore(runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for relation in (table, projects):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(relation)))


def physical_plans(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


@pytest.mark.asyncio
async def test_plan_readiness_preserves_frozen_decision_and_runtime_project_replay(plan_login, tmp_path):
    p = plan_login
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    # Original service, controlled SequenceModel and memory sources form the
    # complete plan; only its persistence is exercised under this real LOGIN.
    async with planned(source_dir, live=False) as (_, _, _, _, plan, _, _):
        assert plan.decision.items and plan.evidence and plan.rounds
        other_project = str(uuid4())
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for project_id in (plan.project_id, other_project):
                cur.execute(sql.SQL("INSERT INTO {} VALUES (%s)").format(
                    sql.Identifier(p.tables[1])), (project_id,))
        original = await p.original.save(plan)
        before = physical_plans(p)
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_plan", (p.table,))
            assert not any(cur.fetchone().values())
        await p.store.initialize()
        await p.store.initialize()
        assert physical_plans(p) == before
        assert await p.store.get(plan.project_id, plan.id) == original
        assert await p.store.get(other_project, plan.id) is None
        assert await p.store.get(plan.project_id, str(uuid4())) is None
        changed = plan.model_copy(update={"summary": "changed input must not replace frozen output",
            "rounds": [], "warnings": ["new uncommitted input"]})
        assert await p.store.save(changed) == original
        assert physical_plans(p) == before
        with pytest.raises(RuntimeError, match="无法保存"):
            await p.store.save(plan.model_copy(update={"project_id": other_project}))
        assert physical_plans(p) == before
        fresh = plan.model_copy(update={"id": str(uuid4())})
        assert await p.store.save(fresh) == fresh
        assert await p.store.get(plan.project_id, plan.id) == original
        after = physical_plans(p)
        await p.store.initialize()
        assert physical_plans(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "record", "project_id", "created_at", "key", "deferred"])
async def test_plan_missing_schema_contract_is_not_repaired(plan_login, damage):
    p = plan_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"record", "project_id", "created_at"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (id) DEFERRABLE").format(sql.Identifier(p.table)))
    before = physical_plans(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_plans(p) == before


def test_case_plans_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_plans"])
    assert config.postgres_preinitialized_components == ["case_plans"]
