"""Prepared parsing tasks retain original snapshots and domain recovery rules."""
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

from src.application.documents.parser_factory import DocumentParserFactory
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.runtime.postgres_document_parse_store import PostgresDocumentParseStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.document_parsing import (
    DocumentParseSeed, DocumentParseSnapshot, DocumentParseTaskRequest, DocumentParseOptions,
    DocumentParsingSettings, DocumentParsingSettingsRecord, DocumentParseFailureArtifact,
)
from tests.test_api_doc_schema_lifecycle import (
    document_login, document_version, physical_documents,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def parse_login(document_login):
    p = document_login
    admin, runtime = p.admin_settings, p.settings
    outbox = "parse_outbox_" + uuid4().hex[:16]
    admin.database.postgres_task_outbox_table = outbox
    runtime.database.postgres_task_outbox_table = outbox
    runtime.database.postgres_preinitialized_components = ["api_documents", "task_outbox", "document_parse"]
    original = PostgresDocumentParseStore(admin)
    await original.initialize()
    await PostgresTaskOutbox(admin).initialize()
    tables = [*original.tables, outbox]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER TABLE {} ADD COLUMN status TEXT NOT NULL DEFAULT 'active'").format(
                sql.Identifier(admin.database.postgres_project_table)))
            cur.execute(sql.SQL("GRANT SELECT,UPDATE(status) ON {} TO {}").format(
                sql.Identifier(admin.database.postgres_project_table), sql.Identifier(p.p.role)))
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.p.role)))
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (outbox,))
            sequence = cur.fetchone()["sequence"]
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.p.role)))
        record, version, submission = document_version(p)
        await p.original.create(record, version=version, submission=submission)
        parsed = DocumentParserFactory().parse(filename=record.original_asset.filename,
            content=b"schema-original-v1", options=DocumentParseOptions())
        assert parsed.source_sha256 == record.original_asset.sha256
        seed = DocumentParseSeed(project_id=p.project_id, document_id=record.id, version_id=version.id,
            original_asset=record.original_asset, options=parsed.options, parser=parsed.parser,
            config=DocumentParsingSettingsRecord(scope_key="global", revision=1, payload=DocumentParsingSettings()))
        yield SimpleNamespace(base=p, admin_settings=admin, settings=runtime, tables=tables, original=original,
            store=PostgresDocumentParseStore(runtime), seed=seed, result=parsed,
            stream="qa:test:parse-schema:" + uuid4().hex)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_parse(p):
    result = physical_documents(p.base)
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


async def submit(p, key, *, store=None):
    request = DocumentParseTaskRequest(creation_key=key, version_id=p.seed.version_id)
    return await (store or p.original).submit(p.seed, creation_key=key,
        request_hash=PostgresDocumentParseStore.request_hash(request), stream=p.stream)


def snapshot(p, claim):
    encoded = p.result.model_dump_json().encode("utf-8")
    return DocumentParseSnapshot(id=str(uuid4()), task_id=claim.task.id, seed=p.seed,
        storage_uri="fixture://parse-metadata-only/" + claim.task.id,
        sha256=hashlib.sha256(encoded).hexdigest(), size_bytes=len(encoded), status=p.result.status,
        parser=p.result.parser, dependency_versions=p.result.dependency_versions, warnings=p.result.warnings,
        created_at=datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_parse_readiness_preserves_snapshot_failure_metadata_and_runtime_resume(parse_login):
    p = parse_login
    queued = await submit(p, "original-queued")
    running = await submit(p, "original-result")
    old = await p.original.claim(p.seed.project_id, running.id, worker_id="same-worker")
    saved_snapshot = snapshot(p, old)
    await p.original.save_snapshot_checkpoint(old, saved_snapshot)
    completed = await submit(p, "original-completed")
    completed_claim = await p.original.claim(p.seed.project_id, completed.id, worker_id="completed")
    original_snapshot = snapshot(p, completed_claim)
    await p.original.save_snapshot_checkpoint(completed_claim, original_snapshot)
    completed = await p.original.finish(completed_claim)
    failed = await submit(p, "original-failed")
    failed_claim = await p.original.claim(p.seed.project_id, failed.id, worker_id="failed")
    artifact = DocumentParseFailureArtifact(storage_uri="fixture://failure-metadata-only",
        sha256=hashlib.sha256(b"original failure").hexdigest(), size_bytes=len(b"original failure"), exit_code=12)
    failed = await p.original.finish(failed_claim, error_code="fixture_failure", failure_artifact=artifact)
    originals = await p.original.list_tasks(p.seed.project_id, p.seed.document_id)
    assert {task.status for task in originals.items} == {"queued", "running", "completed", "failed"}
    before = physical_parse(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_task", (p.original._tasks,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_parse(p) == before
    assert await p.store.list_tasks(p.seed.project_id, p.seed.document_id) == originals
    assert await p.store.get_snapshot(p.seed.project_id, p.seed.document_id, original_snapshot.id) == original_snapshot
    assert await p.store.get(str(uuid4()), running.id) is None
    assert (await submit(p, "original-queued", store=p.store)).id == queued.id
    assert (await p.store.get(p.seed.project_id, failed.id)).failure_artifact == artifact
    for task in (completed, failed):
        assert await p.store.claim(p.seed.project_id, task.id, worker_id="terminal") is None
    assert await p.store.claim(p.seed.project_id, running.id, worker_id="other") is None
    assert physical_parse(p) == before
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s").format(
            sql.Identifier(p.original._tasks)), (running.id,))
    resumed = await p.store.claim(p.seed.project_id, running.id, worker_id="same-worker")
    assert resumed.snapshot == saved_snapshot and resumed.seed == p.seed
    assert resumed.task.attempt_no == 2 and resumed.task.deadline_at == old.task.deadline_at
    assert resumed.attempt_id != old.attempt_id and resumed.lease_token != old.lease_token
    before_stale = physical_parse(p)
    for operation in (
        p.store.heartbeat(old), p.store.save_snapshot_checkpoint(old, saved_snapshot), p.store.finish(old),
    ):
        with pytest.raises(ContinuationLeaseLostError):
            await operation
    assert physical_parse(p) == before_stale
    assert (await p.store.finish(resumed)).snapshot_id == saved_snapshot.id
    assert await p.store.latest_snapshot(p.seed.project_id, p.seed.document_id, p.seed.version_id) == original_snapshot
    assert (await submit(p, "runtime-new", store=p.store)).status == "queued"
    after = physical_parse(p)
    await p.store.initialize()
    assert physical_parse(p) == after


@pytest.mark.asyncio
async def test_runtime_parse_snapshot_and_terminal_roll_back_together(parse_login):
    p = parse_login
    task = await submit(p, "rollback-result", store=p.store)
    claim = await p.store.claim(p.seed.project_id, task.id, worker_id="runtime")
    result = snapshot(p, claim)
    await p.store.save_snapshot_checkpoint(claim, result)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_fixture_terminal CHECK(status<>'completed')").format(
            sql.Identifier(p.original._tasks)))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_fixture_terminal"):
        await p.store.finish(claim)
    assert physical_parse(p) == before
    assert await p.store.get_snapshot(p.seed.project_id, p.seed.document_id, result.id) is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_fixture_terminal").format(sql.Identifier(p.original._tasks)))
    assert (await p.store.finish(claim)).snapshot_id == result.id


@pytest.mark.asyncio
async def test_runtime_parse_outbox_rejection_rolls_back_task(parse_login):
    p = parse_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_fixture_delivery CHECK(stream<>{})").format(
            sql.Identifier(p.original._outbox), sql.Literal(p.stream)))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_fixture_delivery"):
        await submit(p, "rejected", store=p.store)
    assert physical_parse(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("task", "missing"), ("snapshot", "missing"), ("task", "seed"), ("task", "checkpoint"),
    ("task", "failure_artifact"), ("snapshot", "record"), ("task", "key"), ("snapshot", "key"),
    ("task", "scope_key"), ("snapshot", "scope_key"),
])
async def test_parse_missing_schema_contract_is_not_repaired(parse_login, relation, damage):
    p = parse_login
    table = p.original._tasks if relation == "task" else p.original._snapshots
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            if relation == "task":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._snapshots)))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"seed", "checkpoint", "failure_artifact", "record"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
        else:
            if relation == "task" and damage == "key":
                cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) "
                    "AND confrelid=to_regclass(%s) AND contype='f'", (p.original._snapshots, table))
                for row in cur.fetchall():
                    cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                        sql.Identifier(p.original._snapshots), sql.Identifier(row["conname"])))
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (table, "p" if damage == "key" else "u"))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


def test_document_parse_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["document_parse"])
    assert config.postgres_preinitialized_components == ["document_parse"]
