"""Prepared logical-operation index preserves a captured original Job receipt."""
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

from src.application.runtime.case_action_binding import CaseActionBinding
from src.application.runtime.case_operation import operation_identity, RECEIPT_KEY
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_case_operations import PostgresCaseOperations
from src.schemas.tool_job import ToolJobRecord
from tests.test_tool_job_schema_lifecycle import (
    tool_login, physical_tools, restricted_checkpoint_login, checkpoint_harness, harness,
    backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def operation_login(tool_login):
    p = tool_login
    original = PostgresCaseOperations(p.admin_settings)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components.append("case_operations")
    path = Path(__file__).resolve().parents[2] / (
        "docs/upgrade_2026-10-03/p4-preparation-scope-provenance-diagnostic/replay-provenance-input/verification.json")
    captured = ToolJobRecord.model_validate(json.loads(path.read_text(encoding="utf-8"))["original_job"])
    binding = CaseActionBinding.model_validate(captured.metadata["case_action_binding"])
    identity = operation_identity(captured, binding)
    assert all(captured.metadata[RECEIPT_KEY].get(key) == value for key, value in identity.items())
    await p.original.save_job(captured)
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(original.table), sql.Identifier(p.p.role)))
        yield SimpleNamespace(base=p, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresCaseOperations(p.settings), captured=captured, identity=identity)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(original.table)))


def physical_operations(p):
    result = physical_tools(p.base)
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


@pytest.mark.asyncio
async def test_operation_readiness_keeps_captured_identity_origin_and_dispatch_receipt(operation_login):
    p = operation_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        registered = p.original.register(cur, p.identity, p.captured)
    before = physical_operations(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_operation", (p.original.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_operations(p) == before
    assert await p.store.validate_job(p.captured) == p.captured.metadata[RECEIPT_KEY]
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        assert p.store.read(cur, p.identity["operation_id"]) == registered
        assert p.store.find_by_scope_and_operation_key(cur, p.identity["scope"],
            p.identity["scope"]["operation_key"]) == registered
        assert p.store.read(cur, uuid4().hex) is None
        assert p.store.validate_origin(registered, p.captured) == p.identity
    assert physical_operations(p) == before


@pytest.mark.asyncio
async def test_runtime_operation_registers_original_and_duplicate_keys_never_replace_it(operation_login):
    p = operation_login
    await p.store.initialize()
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        registered = p.store.register(cur, p.identity, p.captured)
    assert await p.store.validate_job(p.captured) == p.captured.metadata[RECEIPT_KEY]
    before = physical_operations(p)
    for identity in (p.identity, {**p.identity, "operation_id": "rejected-duplicate-origin"}):
        with pytest.raises(IntegrityError):
            with postgres_connect(p.settings) as conn, conn.cursor() as cur:
                p.store.register(cur, identity, p.captured)
        assert physical_operations(p) == before
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        assert p.store.read(cur, p.identity["operation_id"]) == registered
    assert await p.base.store.get_job(p.captured.id) == p.captured


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "record", "origin_job_id", "primary_key", "origin_key"])
async def test_operation_schema_contract_is_checked_without_repair(operation_login, damage):
    p = operation_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.table)))
        elif damage in {"record", "origin_job_id"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.original.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (p.original.table, "p" if damage == "primary_key" else "u"))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.original.table), sql.Identifier(name)))
    before = physical_operations(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_operations(p) == before


@pytest.mark.asyncio
async def test_runtime_operation_registration_uses_the_original_caller_transaction(operation_login):
    p = operation_login
    await p.store.initialize()
    before = physical_operations(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.register(cur, p.identity, p.captured)
            p.store.register(cur, {**p.identity, "operation_id": "rejected-duplicate-origin"}, p.captured)
    assert physical_operations(p) == before


def test_case_operations_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_operations"])
    assert config.postgres_preinitialized_components == ["case_operations"]
