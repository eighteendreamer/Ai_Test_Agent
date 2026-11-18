"""Runtime readiness preserves original embedding effects and settlement lineage."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.model_clients.base import ProviderClientError
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.embedding_task_handler import EmbeddingTaskHandler
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.embedding_task import TestCaseEmbeddingTask as EmbeddingTask
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_case_embedding_application import handler
from tests.test_case_embedding_settlement_recovery import interrupted_completion
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_test_case_embedding_pipeline import _case, _version, _task_payload
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def embedding_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    settings = p.h.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    db = settings.database
    for field, kind in (("postgres_embedding_job_table", "job"), ("postgres_test_case_table", "case"),
        ("postgres_test_case_version_table", "version"), ("postgres_test_case_embedding_table", "vector"),
        ("postgres_task_outbox_table", "outbox")):
        setattr(db, field, f"embedding_schema_{kind}_{suffix}")
    jobs = PostgresEmbeddingJobStore(settings, lease_seconds=300)
    vectors = PostgresTestCaseEmbeddingStore(settings)
    outbox = PostgresTaskOutbox(settings)
    case_id, version_id, project_id = (str(uuid4()) for _ in range(3))
    payload = EmbeddingTask.model_validate(_task_payload()).model_dump(mode="json")
    payload.update(task_id="schema-embedding-" + suffix, source_id=version_id,
        case_id=case_id, case_version_id=version_id, project_id=project_id)
    case = _case(active_version_id=version_id).model_copy(update={"id": case_id, "project_id": project_id})
    version = _version().model_copy(update={"id": version_id, "case_id": case_id})
    # Same source rows as test_embedding_job_recovery, inside this fixture's
    # original UUID database so its real LOGIN has no cross-database grants.
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute(f"CREATE TABLE {db.postgres_test_case_table} "
            "(id UUID PRIMARY KEY,project_id UUID,lifecycle_status TEXT,active_version_id UUID,record JSONB)")
        cur.execute(f"CREATE TABLE {db.postgres_test_case_version_table} "
            "(id UUID PRIMARY KEY,case_id UUID,content_hash TEXT,record JSONB)")
        cur.execute(f"INSERT INTO {db.postgres_test_case_table} VALUES (%s,%s,'active',%s,%s::jsonb)",
            (case_id, project_id, version_id, case.model_dump_json()))
        cur.execute(f"INSERT INTO {db.postgres_test_case_version_table} VALUES (%s,%s,%s,%s::jsonb)",
            (version_id, case_id, version.content_hash, version.model_dump_json()))
    await jobs.initialize()
    await vectors.initialize()
    await outbox.initialize()
    stream = "qa:test:embedding-schema:" + suffix
    assert await jobs.enqueue(payload=payload, stream=stream, outbox_table=db.postgres_task_outbox_table)
    runtime = p.settings.model_copy(deep=True)
    for field in ("postgres_embedding_job_table", "postgres_test_case_table", "postgres_test_case_version_table",
        "postgres_test_case_embedding_table", "postgres_task_outbox_table"):
        setattr(runtime.database, field, getattr(db, field))
    runtime.database.postgres_preinitialized_components = ["task_outbox", "embedding_jobs"]
    tables = (db.postgres_embedding_job_table, db.postgres_task_outbox_table, db.postgres_test_case_embedding_table,
        db.postgres_test_case_version_table, db.postgres_test_case_table)
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (db.postgres_task_outbox_table,))
            sequence = cur.fetchone()["sequence"]
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        h = SimpleNamespace(settings=settings, jobs=jobs, vectors=vectors, payload=payload)
        yield SimpleNamespace(p=p, h=h, settings=runtime, admin_settings=settings, tables=tables,
            outbox=outbox, stream=stream, store=PostgresEmbeddingJobStore(runtime, lease_seconds=300))
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_embedding(p):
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


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["completed", "unknown", "settlement"])
async def test_embedding_readiness_preserves_original_provider_application_and_settlement_facts(embedding_login, phase):
    p = embedding_login
    h = p.h
    with embedding_endpoint("openai", outcome=500 if phase == "unknown" else 200) as endpoint:
        if phase == "unknown":
            with pytest.raises(ProviderClientError):
                await handler(h, endpoint)(QueuedTask("original", h.payload))
        elif phase == "settlement":
            await interrupted_completion(h, endpoint)
            successor = await h.jobs.ensure_settlement(h.payload["task_id"])
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
                    ("embedding:" + successor.task_id,))
                settlement_payload = cur.fetchone()["payload"]
        else:
            await handler(h, endpoint)(QueuedTask("original", h.payload))
        assert len(endpoint.requests) == 1
        original = await h.jobs.get(h.payload["task_id"])
        assert original.provider_operation is not None and original.completion_intent is not None
        if phase == "completed":
            assert original.completion_receipt is not None and original.vector_application is not None
        before = physical_embedding(p)
        await p.store.initialize()
        await PostgresTaskOutbox(p.settings).initialize()
        await p.store.initialize()
        assert physical_embedding(p) == before, "Readiness rewrote original provider, vector, completion or source facts"
        assert await p.store.get(h.payload["task_id"]) == original
        endpoint.state.outcome = 200
        runtime_h = SimpleNamespace(settings=p.settings, payload=h.payload,
            vectors=PostgresTestCaseEmbeddingStore(p.settings))
        await handler(runtime_h, endpoint)(QueuedTask("redelivered", h.payload))
        assert len(endpoint.requests) == 1
        assert physical_embedding(p) == before
        if phase == "settlement":
            class NoEmbedding:
                async def index_active_version(self, **kwargs):
                    pytest.fail("Settlement-only job entered provider execution")
            await EmbeddingTaskHandler(NoEmbedding(), p.store, worker_id="runtime-settlement")(
                QueuedTask("settlement", settlement_payload))
            settled = await p.store.get(successor.task_id)
            assert settled.status == "completed" and settled.settlement_receipt is not None
            assert await p.store.get(h.payload["task_id"]) == original
            assert len(endpoint.requests) == 1
            after = physical_embedding(p)
            await p.store.initialize()
            assert physical_embedding(p) == after


@pytest.mark.asyncio
async def test_embedding_readiness_keeps_presend_claim_and_original_outbox_atomicity(embedding_login):
    p = embedding_login
    h = p.h
    before = physical_embedding(p)
    await p.store.initialize()
    assert physical_embedding(p) == before
    claim = await p.store.begin(h.payload["task_id"], worker_id="runtime")
    assert claim.attempts == 1 and claim.provider_operation is None
    assert await p.store.begin(h.payload["task_id"], worker_id="foreign") is None
    assert await p.store.fail(claim.task_id, worker_id=claim.worker_id,
        expected_attempt=claim.attempts, error_type="ControlledPresendFailure")
    retry = await p.store.begin(claim.task_id, worker_id="retry")
    assert retry.attempts == 2
    assert not await p.store.fail(claim.task_id, worker_id=claim.worker_id,
        expected_attempt=claim.attempts, error_type="LateOriginalFailure")
    payload = {**h.payload, "task_id": "runtime-embedding-" + uuid4().hex}
    assert await p.store.enqueue(payload=payload, stream=p.stream, outbox_table=p.tables[1])
    saved = physical_embedding(p)
    assert not await p.store.enqueue(payload=payload, stream=p.stream, outbox_table=p.tables[1])
    assert physical_embedding(p) == saved
    divergent = {**payload, "task_id": "divergent-" + uuid4().hex}
    await p.outbox.ensure(event_key="embedding:" + divergent["task_id"], stream=p.stream, payload=divergent)
    before_divergence = physical_embedding(p)
    with pytest.raises(RuntimeError, match="diverged"):
        await p.store.enqueue(payload=divergent, stream=p.stream, outbox_table=p.tables[1])
    assert await p.store.get(divergent["task_id"]) is None
    assert physical_embedding(p) == before_divergence


@pytest.mark.asyncio
@pytest.mark.parametrize("damage,column", [
    ("missing", None), ("key", None), ("deferred", None),
    *(("column", name) for name in ("recovery_phase", "execution_protocol_version", "provider_operation",
        "vector_application", "vector_replica", "completion_intent", "completion_receipt",
        "execution_kind", "settlement_admission", "settlement_receipt")),
])
async def test_embedding_missing_schema_contract_is_not_repaired(embedding_login, damage, column):
    p = embedding_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[0])))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.tables[0]), sql.Identifier(column)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.tables[0],))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.tables[0]), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (task_id) DEFERRABLE").format(sql.Identifier(p.tables[0])))
    before = physical_embedding(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_embedding(p) == before


def test_embedding_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["embedding_jobs"])
    assert config.postgres_preinitialized_components == ["embedding_jobs"]
