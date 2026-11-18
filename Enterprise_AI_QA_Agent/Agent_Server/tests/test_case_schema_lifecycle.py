"""Prepared case catalogs retain immutable content and exact reviewed versions."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.test_cases.case_service import TestCaseService as CaseService
from src.application.test_cases.case_store import DuplicateCaseKeyError, PostgresTestCaseStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_management import TestCaseRecord as CaseRecord, TestCaseDraftCreateRequest as Draft
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def case_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    admin.database.postgres_project_table = "case_project_" + suffix
    admin.database.postgres_test_case_table = "case_schema_" + suffix
    admin.database.postgres_test_case_version_table = "version_schema_" + suffix
    projects = [str(uuid4()), str(uuid4())]
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY)").format(
            sql.Identifier(admin.database.postgres_project_table)))
        for project_id in projects:
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s)").format(
                sql.Identifier(admin.database.postgres_project_table)), (project_id,))
    original = PostgresTestCaseStore(admin)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    for field in ("project", "test_case", "test_case_version"):
        setattr(runtime.database, "postgres_" + field + "_table",
            getattr(admin.database, "postgres_" + field + "_table"))
    runtime.database.postgres_preinitialized_components = ["test_cases"]
    tables = [admin.database.postgres_test_case_version_table, admin.database.postgres_test_case_table,
        admin.database.postgres_project_table]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables[:2]:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, tables=tables, projects=projects,
            original=original, store=PostgresTestCaseStore(runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_cases(p):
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


def captured_draft(p, *, project=None, key="retention"):
    source = Path(__file__).resolve().parents[2] / "docs/upgrade_2026-10-03/p4-impact-input-final/md/input.json"
    captured = next(entry for entry in json.loads(source.read_text(encoding="utf-8"))["input"]["cases"]
        if entry["case"]["case_key"] == "retention")
    fields = {"content_json", "execution_notes", "generation_metadata", "source_refs",
        "model_key", "prompt_version", "skill_versions"}
    payload = Draft(case_key=key, title=captured["case"]["title"], mode_key="api_testing", case_type="json",
        **{name: captured["version"][name] for name in fields})
    now = datetime.now(timezone.utc)
    case = CaseRecord(id=str(uuid4()), project_id=project or p.projects[0], case_key=key, title=payload.title,
        mode_key=payload.mode_key, case_type=payload.case_type, created_at=now, updated_at=now)
    builder = CaseService(store=p.original, project_service=SimpleNamespace())
    version = builder._build_version(case_id=case.id, version_number=1, payload=payload, created_at=now)
    return case, version


@pytest.mark.asyncio
async def test_case_readiness_preserves_reviewed_version_and_runtime_history(case_login):
    p = case_login
    case, v1 = await p.original.create(*captured_draft(p))
    now = datetime.now(timezone.utc)
    await p.original.transition_version_review(case.id, v1.id, "submitted", now, request_id="review-v1")
    await p.original.transition_version_review(case.id, v1.id, "activated", now, request_id="enable-v1")
    _, v2 = await p.original.append_version(case.id, v1.model_copy(update={"id": str(uuid4())}))
    original = await p.original.get_case(case.id)
    versions = await p.original.list_versions(case.id)
    assert len(v1.content_json["steps"]) == 12
    assert original.active_version_id == v1.id and original.version_reviews[v2.id].status == "draft"
    before = physical_cases(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        for table in p.tables[:2]:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_case", (table,))
            assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_cases(p) == before
    assert await p.store.get_case(case.id) == original
    assert await p.store.list_versions(case.id) == versions
    active = await p.store.get_active_case_versions([case.id])
    assert active[case.id] == (original, v1)
    with pytest.raises(ValueError, match="未评审草稿"):
        await p.store.transition_version_review(case.id, v2.id, "activated", now)
    assert physical_cases(p) == before
    await p.store.transition_version_review(case.id, v2.id, "submitted", now, request_id="review-v2")
    await p.store.transition_version_review(case.id, v2.id, "activated", now, request_id="enable-v2",
        expected_active=v1.id, check_active=True)
    replay = await p.store.transition_version_review(case.id, v1.id, "activated", now, request_id="enable-v1")
    assert replay.active_version_id == v2.id
    assert len([e for e in replay.version_reviews[v1.id].events if e.request_id == "enable-v1"]) == 1
    assert await p.store.get_version(v1.id) == v1
    same_project = captured_draft(p)
    before_duplicate = physical_cases(p)
    with pytest.raises(DuplicateCaseKeyError):
        await p.store.create(*same_project)
    assert physical_cases(p) == before_duplicate
    other, _ = await p.store.create(*captured_draft(p, project=p.projects[1]))
    assert (await p.store.get_case_by_key(p.projects[0], "retention")).id == case.id
    assert (await p.store.get_case_by_key(p.projects[1], "retention")).id == other.id
    assert await p.store.count_by_project(p.projects[0]) == 1
    _, v3 = await p.store.append_version(case.id, v1.model_copy(update={"id": str(uuid4())}))
    assert v3.version == 3 and (await p.store.get_case(case.id)).active_version_id == v2.id
    assert await p.store.get_version(v1.id) == v1
    after = physical_cases(p)
    await p.store.initialize()
    assert physical_cases(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("catalog", "missing"), ("versions", "missing"), ("catalog", "record"), ("versions", "record"),
    ("catalog", "id_key"), ("versions", "id_key"), ("catalog", "scope_key"), ("versions", "scope_key"),
])
async def test_case_missing_schema_contract_is_not_repaired(case_login, relation, damage):
    p = case_login
    table = p.tables[1] if relation == "catalog" else p.tables[0]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            if relation == "catalog":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[0])))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "record":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN record").format(sql.Identifier(table)))
        else:
            if damage == "id_key" and relation == "catalog":
                cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='f'",
                    (p.tables[0],))
                for row in cur.fetchall():
                    cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                        sql.Identifier(p.tables[0]), sql.Identifier(row["conname"])))
            kind = "p" if damage == "id_key" else "u"
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (table, kind))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(table), sql.Identifier(name)))
    before = physical_cases(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_cases(p) == before


def test_case_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["test_cases"])
    assert config.postgres_preinitialized_components == ["test_cases"]
