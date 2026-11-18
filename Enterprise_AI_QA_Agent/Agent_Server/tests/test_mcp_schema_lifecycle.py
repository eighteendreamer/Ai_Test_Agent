"""Prepared MCP configuration is readied without legacy migration at startup."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.mcp.server_store import PostgresMCPServerStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.integration import IntegrationRecord
from src.schemas.mcp_management import MCPServerCreateRequest, MCPServerUpdateRequest
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def mcp_login(restricted_checkpoint_login, tmp_path):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    table = "mcp_schema_" + uuid4().hex[:16]
    admin.database.postgres_mcp_server_table = table
    admin.data_dir = str(tmp_path)
    original = PostgresMCPServerStore(settings=admin)
    await original.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_mcp_server_table = table
    runtime.database.postgres_preinitialized_components = ["mcp_servers"]
    runtime.data_dir = str(tmp_path)
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, table=table,
            original=original, store=PostgresMCPServerStore(settings=runtime))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_mcp(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (p.table,))
        oid = cur.fetchone()["oid"]
        rows = []
        if oid:
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows = [row["value"] for row in cur.fetchall()]
    return oid, schema.get(p.table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()


def legacy_integration():
    now = datetime.now(timezone.utc)
    return IntegrationRecord(id="legacy-" + uuid4().hex, name="original legacy", kind="mcp", enabled=False,
        transport="http", endpoint_url="http://127.0.0.1:1/schema-only", capabilities=["tools"],
        created_at=now, updated_at=now)


@pytest.mark.asyncio
async def test_mcp_readiness_preserves_migrated_configuration_and_runtime_management(mcp_login):
    p = mcp_login
    source = legacy_integration()
    assert await p.original.migrate_legacy_integrations([source]) == 1
    migrated, = await p.original.list_servers()
    modified = await p.original.update_server(migrated.id, MCPServerUpdateRequest(
        name="operator-edited", purpose="original purpose", metadata={**migrated.metadata, "retained": True}))
    original = await p.original.create_server(MCPServerCreateRequest(name="disabled stdio", enabled=False,
        config={"command": "metadata-only-command", "args": ["retained"]}))
    # Capture the original persisted projection: its codec normalizes UTC
    # timestamps and derives description from purpose, unlike mutation returns.
    modified = await p.original.get_server(modified.id)
    original = await p.original.get_server(original.id)
    assert modified.name == "operator-edited" and modified.purpose == "original purpose"
    assert modified.metadata["retained"] is True
    before = physical_mcp(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_server", (p.table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert await p.store.migrate_legacy_integrations([source]) == 0
    assert physical_mcp(p) == before
    assert await p.store.get_server(migrated.id) == modified
    assert await p.store.get_server(original.id) == original
    fresh = await p.store.create_server(MCPServerCreateRequest(name="runtime config", enabled=False,
        endpoint_url="http://127.0.0.1:1/runtime-metadata", supported_protocols=["streamable_http"]))
    updated = await p.store.update_server(fresh.id, MCPServerUpdateRequest(name="runtime-updated"))
    assert updated.id == fresh.id and updated.enabled is False
    assert await p.store.get_server(original.id) == original
    after = physical_mcp(p)
    await p.store.initialize()
    assert physical_mcp(p) == after


@pytest.mark.asyncio
async def test_runtime_mcp_missing_legacy_migration_is_rejected_without_inserting_configuration(mcp_login):
    p = mcp_login
    existing, missing = legacy_integration(), legacy_integration()
    api = missing.model_copy(update={"id": "api-" + uuid4().hex, "kind": "api"})
    assert await p.original.migrate_legacy_integrations([existing]) == 1
    before = physical_mcp(p)
    with pytest.raises(ValueError, match="preinitialized|maintenance"):
        await p.store.migrate_legacy_integrations([existing, api, missing])
    assert physical_mcp(p) == before, "Runtime startup performed an unapproved legacy migration"
    assert await p.original.migrate_legacy_integrations([existing, api, missing]) == 1
    maintained = physical_mcp(p)
    await p.store.initialize()
    assert await p.store.migrate_legacy_integrations([existing, api, missing]) == 0
    assert physical_mcp(p) == maintained


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "config", "purpose", "supported_protocols", "key", "deferred"])
async def test_mcp_missing_schema_contract_is_not_repaired(mcp_login, damage):
    p = mcp_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"config", "purpose", "supported_protocols"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (id) DEFERRABLE").format(sql.Identifier(p.table)))
    before = physical_mcp(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_mcp(p) == before


def test_mcp_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["mcp_servers"])
    assert config.postgres_preinitialized_components == ["mcp_servers"]
