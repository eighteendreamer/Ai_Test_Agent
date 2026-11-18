"""Prepared suite catalogs retain explicit case versions and item order."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.test_suites.suite_store import PostgresTestSuiteStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.suite_management import TestSuiteRecord as Suite, TestSuiteItemRecord as Item
from tests.test_case_schema_lifecycle import (
    case_login, captured_draft, physical_cases,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def suite_login(case_login):
    p = case_login
    suffix = uuid4().hex[:16]
    for settings in (p.admin_settings, p.settings):
        settings.database.postgres_test_suite_table = "suite_schema_" + suffix
        settings.database.postgres_test_suite_item_table = "suite_items_" + suffix
    original = PostgresTestSuiteStore(p.admin_settings)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components.append("test_suites")
    tables = [original._item_table, original._suite_table]
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.p.role)))
        cases = []
        for key in ("first", "second"):
            case, version = await p.original.create(*captured_draft(p, key=key))
            now = datetime.now(timezone.utc)
            await p.original.transition_version_review(case.id, version.id, "submitted", now, request_id="review-" + key)
            await p.original.transition_version_review(case.id, version.id, "activated", now, request_id="enable-" + key)
            cases.append((case, version))
        yield SimpleNamespace(base=p, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresTestSuiteStore(p.settings), tables=tables, cases=cases)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_suite(p):
    result = physical_cases(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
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


def suite(p, *, project=None):
    now = datetime.now(timezone.utc)
    record = Suite(id=str(uuid4()), project_id=project or p.base.projects[0], name="Fixed original suite",
        description="Exact stored versions; no model execution", created_by="schema-fixture", created_at=now, updated_at=now)
    items = [Item(id=str(uuid4()), suite_id=record.id, case_id=case.id, case_version_id=version.id, position=index)
        for index, (case, version) in enumerate(reversed(p.cases), 1)]
    return record, items


@pytest.mark.asyncio
async def test_suite_readiness_preserves_frozen_versions_order_and_runtime_catalog(suite_login):
    p = suite_login
    frozen = await p.original.create(*suite(p))
    archived = await p.original.create(*suite(p))
    archived = archived.model_copy(update={"suite": await p.original.replace(archived.suite.model_copy(
        update={"status": "archived", "archived_at": datetime.now(timezone.utc)}))})
    case, version = p.cases[0]
    _, newer = await p.base.original.append_version(case.id, version.model_copy(update={"id": str(uuid4())}))
    now = datetime.now(timezone.utc)
    await p.base.original.transition_version_review(case.id, newer.id, "submitted", now, request_id="review-new")
    await p.base.original.transition_version_review(case.id, newer.id, "activated", now, request_id="enable-new",
        expected_active=version.id, check_active=True)
    assert (await p.base.original.get_case(case.id)).active_version_id == newer.id
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_suite", (p.original._suite_table,))
        assert not any(cur.fetchone().values())
    before = physical_suite(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_suite(p) == before
    assert await p.store.get(frozen.suite.id) == frozen
    assert await p.store.get(archived.suite.id) == archived
    assert [item.case_version_id for item in frozen.items] == [v.id for _, v in reversed(p.cases)]
    assert newer.id not in {item.case_version_id for item in frozen.items}
    assert await p.store.get(str(uuid4())) is None
    assert await p.store.count_by_project(p.base.projects[0]) == 2
    assert await p.store.list(project_id=p.base.projects[1], limit=20, offset=0) == ([], False)
    page, more = await p.store.list(project_id=p.base.projects[0], limit=1, offset=0)
    assert len(page) == 1 and more
    assert physical_suite(p) == before
    record, items = suite(p)
    items[1] = items[1].model_copy(update={"case_version_id": newer.id})
    created = await p.store.create(record, items)
    assert created.items[1].case_version_id == newer.id
    updated = record.model_copy(update={"status": "archived", "archived_at": now, "updated_at": now})
    assert await p.store.replace(updated) == updated
    assert (await p.store.get(record.id)).items == items
    assert await p.store.get(frozen.suite.id) == frozen
    after = physical_suite(p)
    await p.store.initialize()
    assert physical_suite(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("suite", "missing"), ("item", "missing"), ("suite", "record"), ("suite", "project_id"),
    ("item", "record"), ("item", "case_version_id"), ("suite", "key"), ("item", "key"),
    ("item", "version_key"), ("item", "position_key"),
])
async def test_suite_schema_contract_is_checked_without_repair(suite_login, relation, damage):
    p = suite_login
    table = p.original._suite_table if relation == "suite" else p.original._item_table
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if relation == "suite" and damage in {"missing", "key"}:
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._item_table)))
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"record", "project_id", "case_version_id"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT c.conname,ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord) AS columns "
                "FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) AND c.contype=%s",
                (table, "p" if damage == "key" else "u"))
            keys = cur.fetchall()
            expected = ("suite_id", "case_id", "case_version_id") if damage == "version_key" else ("suite_id", "position")
            name = keys[0]["conname"] if damage == "key" else next(
                row["conname"] for row in keys if tuple(row["columns"]) == expected)
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_suite(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_suite(p) == before


@pytest.mark.asyncio
async def test_runtime_suite_duplicate_item_rolls_back_catalog_and_all_items(suite_login):
    p = suite_login
    await p.store.initialize()
    record, items = suite(p)
    items[1] = items[1].model_copy(update={"position": items[0].position})
    before = physical_suite(p)
    with pytest.raises(IntegrityError):
        await p.store.create(record, items)
    assert physical_suite(p) == before
    assert await p.store.get(record.id) is None


def test_suites_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["test_suites"])
    assert config.postgres_preinitialized_components == ["test_suites"]
