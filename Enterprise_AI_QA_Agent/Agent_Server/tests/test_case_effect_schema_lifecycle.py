"""Prepared effect evidence retains the original return and its full identity."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.runtime.case_effect_evidence import INTENT_KEY, capture_returned_evidence
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_case_effect_evidence import PostgresCaseEffectEvidence
from tests.test_case_effect_evidence import captured_job
from tests.test_case_operation_schema_lifecycle import (
    operation_login, physical_operations, tool_login, restricted_checkpoint_login,
    checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def effect_login(operation_login, captured_job):
    p = operation_login
    # The original effect test adds a declared intent to its captured Job.
    # This fixture reuses that explicit declaration, not a historical rewrite.
    assert captured_job.model_dump(exclude={"metadata"}) == p.captured.model_dump(exclude={"metadata"})
    assert {key: value for key, value in captured_job.metadata.items() if key != INTENT_KEY} == p.captured.metadata
    await p.base.original.save_job(captured_job)
    original = PostgresCaseEffectEvidence(p.admin_settings)
    await original.initialize()
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        p.original.register(cur, p.identity, captured_job)
    p.settings.database.postgres_preinitialized_components.append("case_effect_evidence")
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(original.table), sql.Identifier(p.base.p.role)))
        yield SimpleNamespace(base=p, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresCaseEffectEvidence(p.settings), captured=captured_job,
            observation=captured_job.metadata["tool_output_observation"])
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(original.table)))


def physical_effects(p):
    result = physical_operations(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (p.original.table,))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.original.table)))
            rows = [row["value"] for row in cur.fetchall()]
    result[p.original.table] = oid, schema.get(p.original.table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


async def read_original_scope(p):
    scope = p.base.identity["scope"]
    return await p.store.list_run_evidence(scope["project_id"], scope["run_id"], scope["plan_id"])


@pytest.mark.asyncio
async def test_effect_readiness_keeps_original_return_hash_objects_and_job_identity(effect_login):
    p = effect_login
    expected = capture_returned_evidence(p.captured, p.captured.output_payload, p.observation)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        p.original.capture(cur, p.captured, p.captured.output_payload, p.observation)
    before = physical_effects(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_effect", (p.original.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_effects(p) == before
    records = await read_original_scope(p)
    assert len(records) == 1
    row = records[0]
    assert row["evidence_state"] == "captured" and row["returned_evidence_available"]
    assert row["returned_evidence"] == expected
    assert row["origin_job"] == p.captured.model_dump(mode="json")
    assert row["operation"] == {**p.base.identity, "origin_job_id": p.captured.id}
    assert expected["objects"][0]["value"] == p.captured.output_payload["task_result"]["response_body"]["order.id"]
    scope = p.base.identity["scope"]
    assert await p.store.list_run_evidence(scope["project_id"], "other-run", scope["plan_id"]) == []
    assert physical_effects(p) == before


@pytest.mark.asyncio
async def test_runtime_effect_capture_and_duplicate_origin_preserve_original_evidence(effect_login):
    p = effect_login
    await p.store.initialize()
    records = await read_original_scope(p)
    assert len(records) == 1 and records[0]["evidence_state"] == "awaiting_reliable_return"
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        p.store.capture(cur, p.captured, p.captured.output_payload, p.observation)
    expected = await read_original_scope(p)
    before = physical_effects(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.capture(cur, p.captured, p.captured.output_payload, p.observation)
    assert await read_original_scope(p) == expected
    assert physical_effects(p) == before
    await p.store.initialize()
    assert physical_effects(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "record", "origin_job_id", "created_at", "primary_key"])
async def test_effect_schema_contract_is_checked_without_repair(effect_login, damage):
    p = effect_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.table)))
        elif damage != "primary_key":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.original.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.original.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.original.table), sql.Identifier(name)))
    before = physical_effects(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_effects(p) == before


@pytest.mark.asyncio
async def test_runtime_effect_capture_remains_in_the_original_caller_transaction(effect_login):
    p = effect_login
    await p.store.initialize()
    before = physical_effects(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.capture(cur, p.captured, p.captured.output_payload, p.observation)
            p.store.capture(cur, p.captured, p.captured.output_payload, p.observation)
    assert physical_effects(p) == before
    records = await read_original_scope(p)
    assert not records[0]["returned_evidence_available"] and records[0]["returned_evidence"] is None


def test_case_effect_evidence_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_effect_evidence"])
    assert config.postgres_preinitialized_components == ["case_effect_evidence"]
