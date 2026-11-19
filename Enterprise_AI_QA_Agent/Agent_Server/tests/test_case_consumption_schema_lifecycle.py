"""Prepared consumption closures retain actual original Jobs and their hashes."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.test_runs.run_store import PostgresTestRunStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_case_action_admission import PostgresCaseActionAdmission
from src.schemas.tool_job import ToolJobRecord
from tests.test_tool_job_schema_lifecycle import (
    tool_login, physical_tools, restricted_checkpoint_login, checkpoint_harness, harness,
    backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def consumption_login(tool_login):
    p = tool_login
    path = Path(__file__).resolve().parents[2] / "docs/upgrade_2026-10-03/p0-startup-order-consumption-phase/passed/verification.json"
    captured = json.loads(path.read_text(encoding="utf-8"))
    closure = captured["closure"]
    jobs = [ToolJobRecord.model_validate(value) for value in captured["jobs"]]
    # Only the foreign-key parent is minimal. Both the actual Job store and
    # original admission/consumption readers run unchanged against PostgreSQL.
    parent = "consumption_parent_" + uuid4().hex[:16]
    for settings in (p.admin_settings, p.settings):
        settings.database.postgres_test_run_item_table = parent
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY)").format(sql.Identifier(parent)))
        cur.execute(sql.SQL("INSERT INTO {} VALUES (%s)").format(sql.Identifier(parent)), (closure["run_item_id"],))
    original_admission = PostgresCaseActionAdmission(runs=PostgresTestRunStore(p.admin_settings), jobs=p.original)
    runtime_admission = PostgresCaseActionAdmission(runs=PostgresTestRunStore(p.settings), jobs=p.store)
    original = original_admission.consumption
    await original.initialize()
    for job in jobs:
        await p.original.save_job(job)
    p.settings.database.postgres_preinitialized_components.append("case_consumption")
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(original.table), sql.Identifier(p.p.role)))
        yield SimpleNamespace(base=p, admin_settings=p.admin_settings, settings=p.settings, parent=parent,
            original=original, store=runtime_admission.consumption, closure=closure, jobs=jobs)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(original.table)))
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(parent)))


def physical_consumption(p):
    result = physical_tools(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in (p.original.table, p.parent):
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


@pytest.mark.asyncio
async def test_consumption_readiness_keeps_captured_closure_and_all_original_job_proofs(consumption_login):
    p = consumption_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        p.original.save(cur, {"new_record": p.closure})
        assert p.original.read(cur, p.closure["run_item_id"]) == p.closure
    before = physical_consumption(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_closure", (p.original.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_consumption(p) == before
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        assert p.store.read(cur, p.closure["run_item_id"]) == p.closure
        assert p.store.read(cur, str(uuid4())) is None
    assert sorted(await p.base.store.list_jobs(), key=lambda job: job.id) == sorted(p.jobs, key=lambda job: job.id)
    assert p.closure["run_item_completed"] is False and len(p.closure["normal_job_refs"]) == 3
    assert physical_consumption(p) == before


@pytest.mark.asyncio
async def test_runtime_consumption_saves_original_closure_and_duplicate_never_replaces_it(consumption_login):
    p = consumption_login
    await p.store.initialize()
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        p.store.save(cur, {"new_record": p.closure})
        assert p.store.read(cur, p.closure["run_item_id"]) == p.closure
    before = physical_consumption(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.save(cur, {"new_record": p.closure})
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        p.store.save(cur, {"new_record": None})
    assert physical_consumption(p) == before
    await p.store.initialize()
    assert physical_consumption(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "run_item_id", "closure_job_id", "record", "created_at", "primary_key", "job_key"])
async def test_consumption_schema_contract_is_checked_without_repair(consumption_login, damage):
    p = consumption_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.table)))
        elif damage in {"run_item_id", "closure_job_id", "record", "created_at"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(p.original.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (p.original.table, "p" if damage == "primary_key" else "u"))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(p.original.table), sql.Identifier(name)))
    before = physical_consumption(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_consumption(p) == before


@pytest.mark.asyncio
async def test_runtime_consumption_closure_stays_in_the_original_caller_transaction(consumption_login):
    p = consumption_login
    await p.store.initialize()
    before = physical_consumption(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.save(cur, {"new_record": p.closure})
            p.store.save(cur, {"new_record": p.closure})
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        assert p.store.read(cur, p.closure["run_item_id"]) is None
    assert physical_consumption(p) == before


def test_case_consumption_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_consumption"])
    assert config.postgres_preinitialized_components == ["case_consumption"]
