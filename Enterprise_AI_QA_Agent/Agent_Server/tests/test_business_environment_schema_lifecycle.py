"""Real configuration captures survive PostgreSQL runtime schema verification."""
from __future__ import annotations

import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.projects.business_environment_service import BusinessEnvironmentService
from src.application.projects.project_service import ProjectService
from src.core.config import DatabaseConfig
from src.infrastructure.application_config_store import MySQLApplicationConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.runtime.postgres_business_environment_store import PostgresBusinessEnvironmentStore
from src.schemas.business_environment import (
    BusinessEnvironmentCaptureRequest, BusinessEnvironmentCreateRequest, BusinessTargetConfiguration,
)
from tests.test_project_schema_lifecycle import (
    project_login, restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema

pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_MYSQL_TESTS") != "1", reason="real owned MySQL configuration table")


@pytest_asyncio.fixture
async def environment_login(project_login):
    h = project_login
    table = "environment_schema_" + uuid4().hex[:12]
    admin = h.admin.model_copy(deep=True)
    admin.database.application_config_table = table
    runtime = h.settings.model_copy(deep=True)
    runtime.database.application_config_table = table
    runtime.database.postgres_preinitialized_components = ["projects", "business_environments"]
    original = PostgresBusinessEnvironmentStore(admin)
    store = PostgresBusinessEnvironmentStore(runtime)
    with mysql_raw_connection(admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS total FROM information_schema.tables "
            "WHERE table_schema=DATABASE() AND table_name=%s", (table,))
        assert cur.fetchone()["total"] == 0
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        for name in original.tables:
            cur.execute("SELECT to_regclass(%s) AS relation", (name,))
            assert cur.fetchone()["relation"] is None
    configs = MySQLApplicationConfigStore(admin)
    original_service = BusinessEnvironmentService(
        store=original, configs=configs, projects=ProjectService(store=h.original))
    created = False
    try:
        # Only this proved-absent UUID table may be removed during cleanup,
        # including a later failure while initializing the PostgreSQL relations.
        configs.initialize()
        created = True
        await original_service.initialize()
        request = BusinessEnvironmentCreateRequest(request_id="original-register", environment_key="stage")
        registered = await original_service.register(h.project.id, request)
        configuration = await original_service.save_configuration(h.project.id, registered.id,
            BusinessTargetConfiguration(display_name="Original fixed target", base_url="http://127.0.0.1:1/original"))
        capture = BusinessEnvironmentCaptureRequest(request_id="original-capture",
            expected_config_revision=configuration.revision, expected_config_sha256=configuration.sha256)
        snapshot = await original_service.capture(h.project.id, registered.id, capture)
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for name in original.tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(name), sql.Identifier(h.p.role)))
        service = BusinessEnvironmentService(store=store, configs=MySQLApplicationConfigStore(runtime), projects=h.service)
        yield SimpleNamespace(h=h, admin=admin, settings=runtime, original=original, store=store,
            service=service, configs=configs, table=table, registered=registered, request=request,
            capture=capture, snapshot=snapshot, configuration=configuration)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for name in original.tables:
                cur.execute("SELECT to_regclass(%s) AS relation", (name,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(sql.Identifier(name), sql.Identifier(h.p.role)))
        if created:
            with mysql_raw_connection(admin) as conn, conn.cursor() as cur:
                cur.execute(f"DROP TABLE `{table}`")


def physical_environment(p):
    schema = _postgres_schema(p.admin)["tables"]
    relations = {}
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        for name in [p.h.table, *p.original.tables]:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (name,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid is not None:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(name)))
                rows = [row["value"] for row in cur.fetchall()]
            relations[name] = (oid, schema.get(name), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM `{p.table}` ORDER BY scope_key,config_key")
        configs = hashlib.sha256(json.dumps([dict(row) for row in cur.fetchall()], default=str, sort_keys=True).encode()).hexdigest()
    return relations, configs


@pytest.mark.asyncio
async def test_preinitialized_environment_service_keeps_original_capture_and_replay(environment_login):
    p = environment_login
    project_id = p.h.project.id
    before = physical_environment(p)
    await p.service.initialize()
    await p.service.initialize()
    assert physical_environment(p) == before
    assert await p.service.get_snapshot(project_id, p.registered.id, p.snapshot.id) == p.snapshot
    assert await p.service.register(project_id, p.request) == p.registered
    changed = await p.service.save_configuration(project_id, p.registered.id,
        BusinessTargetConfiguration(display_name="Later configuration", base_url="http://127.0.0.1:1/later"))
    assert changed.revision == 2
    assert await p.service.capture(project_id, p.registered.id, p.capture) == p.snapshot
    request = BusinessEnvironmentCaptureRequest(request_id="later-capture",
        expected_config_revision=changed.revision, expected_config_sha256=changed.sha256)
    newer = await p.service.capture(project_id, p.registered.id, request)
    assert newer.id != p.snapshot.id and newer.configuration == changed
    assert newer.deployment_status == p.snapshot.deployment_status == "unknown"
    await p.service.archive(project_id, p.registered.id)
    assert await p.service.capture(project_id, p.registered.id, p.capture) == p.snapshot
    assert len((await p.service.list_snapshots(project_id, p.registered.id)).items) == 2
    assert await p.service.get_snapshot(project_id, p.registered.id, p.snapshot.id) == p.snapshot
    assert physical_environment(p)[0][p.h.table] == before[0][p.h.table]
    for name, original in before[0].items():
        assert physical_environment(p)[0][name][:2] == original[:2]


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("snapshots", "missing"), ("snapshots", "column"), ("environments", "column"),
    ("snapshots", "request_key"), ("environments", "request_key"),
])
async def test_preinitialized_environment_contract_damage_is_not_repaired(environment_login, relation, damage):
    p = environment_login
    table = getattr(p.original, "_" + relation)
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        if damage in {"missing", "column"}:
            statement = "DROP TABLE {}" if damage == "missing" else "ALTER TABLE {} DROP COLUMN record"
            cur.execute(sql.SQL(statement).format(sql.Identifier(table)))
        else:
            cur.execute("SELECT c.conname FROM pg_catalog.pg_constraint c "
                "WHERE c.conrelid=to_regclass(%s) AND c.contype='u' AND c.conkey=ARRAY["
                "(SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid AND attname='project_id'),"
                "(SELECT attnum FROM pg_attribute WHERE attrelid=c.conrelid AND attname='request_id')]", (table,))
            constraint = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(constraint)))
    before = physical_environment(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.service.initialize()
    assert physical_environment(p) == before


def test_business_environment_component_is_explicitly_configurable():
    configured = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["resource_quotas", "projects", "business_environments"])
    assert configured.postgres_preinitialized_components[-1] == "business_environments"
