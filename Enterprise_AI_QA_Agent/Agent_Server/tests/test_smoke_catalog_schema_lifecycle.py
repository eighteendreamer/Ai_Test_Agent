"""Prepared legacy smoke catalogs preserve original versions and history."""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.smoke_testing_mode.catalog_store import SmokeCatalogStore, SmokePlanVersionConflictError
from src.modes.smoke_testing_mode.contracts import RegressionCandidateCase, SmokeRunResult
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


TABLES = ("plan_table", "version_table", "run_table", "regression_table", "binding_table")
KEYS = ("plan_id", "id", "run_id", "case_id", "project_scope")


@pytest_asyncio.fixture
async def smoke_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    runtime = p.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    parent = "smoke_project_" + suffix
    projects = [str(uuid4()), str(uuid4())]
    for settings in (admin, runtime):
        settings.database.postgres_project_table = parent
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY)").format(sql.Identifier(parent)))
        for project in projects:
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s)").format(sql.Identifier(parent)), (project,))
    original, store = SmokeCatalogStore(admin), SmokeCatalogStore(runtime)
    for attribute in TABLES:
        table = "smoke_" + attribute + "_" + suffix
        setattr(original, attribute, table)
        setattr(store, attribute, table)
    runtime.database.postgres_preinitialized_components = ["smoke_catalog"]
    await original.initialize()
    try:
        # Reuse the original deterministic planner, without running a case,
        # requesting this loopback URL, or pretending object URIs were uploaded.
        plan = SmokeTestingModeRuntime()._build_plan(objective="Catalog schema fixture",
            target_url="http://127.0.0.1:1", project_scope="legacy-smoke-schema",
            source_bundle={}, arguments={"include_api": False, "include_ui": False})
        await original.save_plan_version(plan, plan_uri="fixture://plan-v1", plan_md_uri="fixture://plan-md-v1")
        revised = plan.model_copy(deep=True, update={"version": 2, "title": "Reviewed original version"})
        await original.save_plan_version(revised, plan_uri="fixture://plan-v2", plan_md_uri="fixture://plan-md-v2",
            revision_reason="review", user_revision="Keep the generated health check")
        approved = revised.model_copy(deep=True, update={"status": "approved_for_execution",
            "rustfs_uris": {"plan_uri": "fixture://plan-v2", "approved_plan_uri": "fixture://approved-v2"}})
        await original.save_plan(approved)
        started = datetime(2026, 10, 23, 8, tzinfo=UTC)
        runs = [SmokeRunResult(run_id=f"schema-legacy-{index}", plan_id=plan.plan_id, plan_version=2,
            project_scope=plan.project_scope, status=status, total_cases=1, selected_case_count=1,
            passed_cases=int(status == "passed"), failed_cases=int(status == "failed"),
            blocked_cases=int(status == "blocked"), started_at=started.isoformat(),
            completed_at=(started + timedelta(seconds=2)).isoformat(), summary="Stored catalog fixture")
            for index, status in enumerate(("passed", "failed", "blocked"))]
        for result in runs:
            await original.save_run(result)
        candidate = RegressionCandidateCase(case_id=plan.cases[0].case_id, source_plan_id=plan.plan_id,
            source_run_id=runs[0].run_id, project_scope=plan.project_scope, case_type="health",
            title=plan.cases[0].title, pass_count=1, last_status="passed", last_passed_at=started.isoformat())
        await original.save_regression_candidates([candidate])
        await original.bind_project_scope(project_id=projects[0], project_scope=plan.project_scope)
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for attribute in TABLES:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(getattr(original, attribute)), sql.Identifier(p.role)))
            # Original unbind is a business operation; checkpoint DELETE remains
            # forbidden, and other smoke catalog tables need no DELETE grant.
            cur.execute(sql.SQL("GRANT DELETE ON {} TO {}").format(
                sql.Identifier(original.binding_table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, parent=parent,
            projects=projects, original=original, store=store, plan=approved, runs=runs, candidate=candidate)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for attribute in reversed(TABLES):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(getattr(original, attribute))))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(parent)))


def physical_smoke(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in [getattr(p.original, attribute) for attribute in TABLES] + [p.parent]:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


@pytest.mark.asyncio
async def test_smoke_readiness_keeps_original_versions_history_bindings_and_all_rows(smoke_login):
    p = smoke_login
    expected = await p.original.get_plan_record(p.plan.plan_id)
    before = physical_smoke(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_plan", (p.original.plan_table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_smoke(p) == before
    assert await p.store.get_plan_record(p.plan.plan_id) == expected
    assert expected["current_version"] == expected["approved_version"] == 2
    assert expected["metadata"] == p.plan.model_dump(mode="json")
    assert await p.store.get_plan_record("missing-plan") is None
    assert await p.store.list_legacy_project_scopes() == [p.plan.project_scope]
    first, more = await p.store.list_legacy_runs(project_scopes=[p.plan.project_scope],
        cursor_started_at=None, cursor_run_id=None, limit=1)
    assert more and first[0]["run_id"] == p.runs[2].run_id
    rest, more = await p.store.list_legacy_runs(project_scopes=[p.plan.project_scope],
        cursor_started_at=first[0]["started_at"], cursor_run_id=first[0]["run_id"], limit=3)
    assert not more and [row["run_id"] for row in rest] == [p.runs[1].run_id, p.runs[0].run_id]
    assert [row["metadata"] for row in first + rest] == [run.model_dump(mode="json") for run in reversed(p.runs)]
    assert await p.store.list_legacy_runs(project_scopes=[], cursor_started_at=None, cursor_run_id=None, limit=1) == ([], False)
    assert await p.store.list_project_scope_bindings(p.projects[0]) == await p.original.list_project_scope_bindings(p.projects[0])
    assert physical_smoke(p) == before


@pytest.mark.asyncio
async def test_smoke_runtime_keeps_original_version_conflicts_atomicity_and_regression_counts(smoke_login):
    p = smoke_login
    await p.store.initialize()
    before = physical_smoke(p)
    stale = p.plan.model_copy(deep=True, update={"version": 1, "title": "Stale"})
    with pytest.raises(SmokePlanVersionConflictError):
        await p.store.save_plan(stale)
    with pytest.raises(SmokePlanVersionConflictError):
        await p.store.save_plan_version(p.plan, plan_uri="fixture://replace", plan_md_uri="")
    assert physical_smoke(p) == before
    # An actual INSERT collision after the original catalog INSERT must roll
    # back that catalog INSERT in the same transaction.
    conflicted = p.plan.model_copy(deep=True, update={"plan_id": "schema-conflict", "version": 1})
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("INSERT INTO {} (id,plan_id,version,created_at) VALUES (%s,%s,1,now())").format(
            sql.Identifier(p.original.version_table)), (conflicted.plan_id + "_v1", "different-source"))
    collision_before = physical_smoke(p)
    with pytest.raises(IntegrityError):
        await p.store.save_plan_version(conflicted, plan_uri="fixture://conflict", plan_md_uri="")
    assert await p.store.get_plan_record(conflicted.plan_id) is None
    assert physical_smoke(p) == collision_before
    proposals = [p.plan.model_copy(deep=True, update={"version": 3, "title": title}) for title in ("A", "B")]
    outcomes = await asyncio.gather(*(p.store.save_plan_version(plan, plan_uri="fixture://v3", plan_md_uri="")
        for plan in proposals), return_exceptions=True)
    assert sum(isinstance(value, SmokePlanVersionConflictError) for value in outcomes) == 1
    assert sum(value is None for value in outcomes) == 1
    saved = await p.store.get_plan_record(p.plan.plan_id)
    assert saved["current_version"] == 3 and saved["metadata"]["title"] in {"A", "B"}
    assert saved["approved_version"] == 2
    failed = p.candidate.model_copy(update={"source_run_id": p.runs[1].run_id, "pass_count": 0,
        "fail_count": 1, "last_status": "failed", "last_passed_at": ""})
    await p.store.save_regression_candidates([failed])
    await p.store.save_regression_candidates([])
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT * FROM {} WHERE case_id=%s").format(sql.Identifier(p.store.regression_table)), (failed.case_id,))
        candidate = cur.fetchone()
    assert (candidate["run_count"], candidate["pass_count"], candidate["fail_count"]) == (2, 1, 1)
    assert candidate["source_plan_id"] == p.plan.plan_id and candidate["source_run_id"] == failed.source_run_id
    assert candidate["last_passed_at"].isoformat() == p.candidate.last_passed_at


@pytest.mark.asyncio
async def test_smoke_runtime_project_binding_keeps_original_ownership_and_unbind(smoke_login):
    p = smoke_login
    await p.store.initialize()
    before = physical_smoke(p)
    await p.store.bind_project_scope(project_id=p.projects[0], project_scope=p.plan.project_scope)
    with pytest.raises(ValueError, match="another project"):
        await p.store.bind_project_scope(project_id=p.projects[1], project_scope=p.plan.project_scope)
    assert not await p.store.unbind_project_scope(project_id=p.projects[1], project_scope=p.plan.project_scope)
    assert physical_smoke(p) == before
    assert await p.store.unbind_project_scope(project_id=p.projects[0], project_scope=p.plan.project_scope)
    assert await p.store.list_project_scope_bindings(p.projects[0]) == []
    rebound = await p.store.bind_project_scope(project_id=p.projects[1], project_scope=p.plan.project_scope)
    assert str(rebound["project_id"]) == p.projects[1]


DAMAGE = [(attribute, "missing") for attribute in TABLES] + list(zip(TABLES,
    ("metadata", "user_revision", "metadata", "last_status", "project_id"))) + [(attribute, "primary_key") for attribute in TABLES] + [
    ("version_table", "version_key"), ("plan_table", "deferred"), ("run_table", "deferred"), ("regression_table", "deferred")]


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,damage", DAMAGE)
async def test_smoke_catalog_schema_is_checked_without_repair(smoke_login, attribute, damage):
    p = smoke_login
    table = getattr(p.original, attribute)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"primary_key", "version_key", "deferred"}:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (table, "u" if damage == "version_key" else "p"))
            constraint = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(constraint)))
            if damage == "deferred":
                column = KEYS[TABLES.index(attribute)]
                cur.execute(sql.SQL("ALTER TABLE {} ADD PRIMARY KEY ({}) DEFERRABLE INITIALLY IMMEDIATE").format(
                    sql.Identifier(table), sql.Identifier(column)))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_smoke(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_smoke(p) == before


def test_smoke_catalog_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["smoke_catalog"])
    assert config.postgres_preinitialized_components == ["smoke_catalog"]
