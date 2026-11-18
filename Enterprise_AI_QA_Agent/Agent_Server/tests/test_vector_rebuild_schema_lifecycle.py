"""Runtime readiness preserves vector rebuild state and original Outbox facts."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_vector_rebuild_job_store import PostgresVectorRebuildJobStore
from src.runtime.vector_rebuild_task_handler import VectorRebuildTaskHandler
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def rebuild_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    suffix = uuid4().hex[:16]
    settings = p.h.settings.model_copy(deep=True)
    settings.database.postgres_vector_rebuild_job_table = "rebuild_schema_" + suffix
    settings.database.postgres_task_outbox_table = "rebuild_outbox_" + suffix
    jobs = PostgresVectorRebuildJobStore(settings, lease_seconds=300)
    outbox = PostgresTaskOutbox(settings)
    await outbox.initialize()
    await jobs.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_vector_rebuild_job_table = jobs._table
    runtime.database.postgres_task_outbox_table = settings.database.postgres_task_outbox_table
    runtime.database.postgres_preinitialized_components = ["task_outbox", "vector_rebuild_jobs"]
    tables = (jobs._table, settings.database.postgres_task_outbox_table)
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (tables[1],))
            sequence = cur.fetchone()["sequence"]
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, settings=runtime, admin_settings=settings, admin=jobs, outbox=outbox,
            tables=tables, stream="qa:test:rebuild-schema:" + suffix,
            store=PostgresVectorRebuildJobStore(runtime, lease_seconds=300),
            runtime_outbox=PostgresTaskOutbox(runtime))
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_rebuild(p):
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
            result[table] = (oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    return result


async def enqueue(p, store, task_id):
    payload = {"schema_version": 1, "task_id": task_id, "task_type": "vector_rebuild_task",
        "embedding_version": "schema-v1", "entity": "memory", "activate": True}
    inserted = await store.enqueue(task_id=task_id, embedding_version="schema-v1", activate=True,
        stream=p.stream, outbox_table=p.tables[1], payload=payload)
    return inserted, payload


@pytest.mark.asyncio
async def test_rebuild_readiness_preserves_all_states_and_terminal_handler_does_not_rebuild(rebuild_login):
    p = rebuild_login
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_job", (p.tables[0],))
        assert not any(cur.fetchone().values())
    tasks = {}
    for phase in ("queued", "claimed", "index_building", "index_failed", "index_validated", "index_activated", "empty"):
        task_id = uuid4().hex
        inserted, payload = await enqueue(p, p.admin, task_id)
        assert inserted
        if phase != "queued":
            assert await p.admin.begin(task_id, worker_id="original")
            if phase == "index_building":
                assert await p.admin.progress(task_id, worker_id="original", status=phase,
                    dimension=2, source_count=3, replicated=1)
            elif phase == "index_failed":
                assert await p.admin.fail(task_id, worker_id="original", error_type="ControlledIndexFailure")
            elif phase != "claimed":
                assert await p.admin.complete(task_id, worker_id="original", status=phase,
                    dimension=2, source_count=3, replicated=3,
                    active_index="controlled-original-index" if phase == "index_activated" else None)
        tasks[phase] = (task_id, payload, await p.admin.get(task_id))
    before = physical_rebuild(p)
    await p.store.initialize()
    await p.runtime_outbox.initialize()
    await p.store.initialize()
    assert physical_rebuild(p) == before, "Readiness changed a state, claim, attempt count or delivery intent"
    class NoRebuild:
        async def rebuild(self, *args, **kwargs):
            pytest.fail("An original terminal vector job was rebuilt")
    handler = VectorRebuildTaskHandler(NoRebuild(), p.store, worker_id="runtime")
    for phase, (task_id, payload, original) in tasks.items():
        assert await p.store.get(task_id) == original
        if phase in {"index_validated", "index_activated", "empty"}:
            await handler(QueuedTask("terminal-original", payload))
            assert not await p.store.begin(task_id, worker_id="foreign")
        elif phase in {"claimed", "index_building"}:
            assert not await p.store.begin(task_id, worker_id="foreign")
            assert not await p.store.progress(task_id, worker_id="foreign", status="index_validating",
                dimension=2, source_count=3, replicated=3)
            assert not await p.store.fail(task_id, worker_id="foreign", error_type="LateForeignFailure")
    assert physical_rebuild(p) == before
    failed_id = tasks["index_failed"][0]
    assert await p.store.begin(failed_id, worker_id="retry")
    assert not await p.store.fail(failed_id, worker_id="original", error_type="LateOriginalFailure")
    assert await p.store.complete(failed_id, worker_id="retry", status="index_validated",
        dimension=2, source_count=3, replicated=3, active_index=None)
    assert (await p.store.get(failed_id)).attempts == 2
    task_id = uuid4().hex
    assert (await enqueue(p, p.store, task_id))[0]
    inserted = physical_rebuild(p)
    assert not (await enqueue(p, p.store, task_id))[0]
    assert physical_rebuild(p) == inserted
    assert await p.store.begin(task_id, worker_id="runtime")
    assert await p.store.complete(task_id, worker_id="runtime", status="empty",
        dimension=None, source_count=0, replicated=0, active_index=None)
    after = physical_rebuild(p)
    await p.store.initialize()
    assert physical_rebuild(p) == after


@pytest.mark.asyncio
async def test_runtime_rebuild_outbox_divergence_rolls_back_original_job_insert(rebuild_login):
    p = rebuild_login
    task_id = uuid4().hex
    await p.outbox.ensure(event_key=f"vector_rebuild:{task_id}", stream=p.stream,
        payload={"task_id": task_id, "retained": True})
    before = physical_rebuild(p)
    await p.store.initialize()
    with pytest.raises(RuntimeError, match="diverged"):
        await enqueue(p, p.store, task_id)
    assert await p.store.get(task_id) is None
    assert physical_rebuild(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "key", "deferred"])
async def test_rebuild_missing_schema_contract_is_not_repaired(rebuild_login, damage):
    p = rebuild_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[0])))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN attempts").format(sql.Identifier(p.tables[0])))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.tables[0],))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.tables[0]), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (task_id) DEFERRABLE").format(sql.Identifier(p.tables[0])))
    before = physical_rebuild(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_rebuild(p) == before


def test_vector_rebuild_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["vector_rebuild_jobs"])
    assert config.postgres_preinitialized_components == ["vector_rebuild_jobs"]
