"""Prepared comparisons preserve both original parse inputs and result history."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import platform
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.documents.difference_engine import compare_snapshots
from src.application.documents.difference_service import result_summary
from src.application.documents.parser_factory import DocumentParserFactory
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_document_difference_store import PostgresDocumentDifferenceStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.document_differences import (
    DocumentDifferenceFailureArtifact, DocumentDifferenceSeed, DocumentDifferenceSettings,
    DocumentDifferenceSettingsRecord, DocumentDifferenceSnapshot, DocumentDifferenceTaskRequest,
)
from src.schemas.document_parsing import DocumentParseSnapshotView
from tests.test_document_parse_schema_lifecycle import (
    parse_login, document_login, document_version, physical_parse,
    snapshot as parse_snapshot, submit as parse_submit,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


@pytest_asyncio.fixture
async def difference_login(parse_login):
    p = parse_login
    views = []
    for number in (1, 2):
        if number == 2:
            previous = await p.base.original.get(p.seed.document_id)
            record, version, submission = document_version(p.base, previous=previous)
            await p.base.original.commit_version(record, version, submission,
                expected_revision=previous.catalog_revision)
            result = DocumentParserFactory().parse(filename=record.filename, content=b"schema-original-v2")
            p.seed = p.seed.model_copy(update={"version_id": version.id, "original_asset": record.original_asset,
                "options": result.options, "parser": result.parser})
            p.result = result
        task = await parse_submit(p, "difference-source-" + str(number))
        claim = await p.original.claim(p.seed.project_id, task.id, worker_id="original-parser")
        source = parse_snapshot(p, claim)
        await p.original.save_snapshot_checkpoint(claim, source)
        await p.original.finish(claim)
        views.append(DocumentParseSnapshotView(snapshot=source, result=p.result))
    original = PostgresDocumentDifferenceStore(p.admin_settings)
    await original.initialize()
    # The shared lifecycle already supports extra input columns. Keep the
    # public configuration contract independently tested below.
    p.settings.database.postgres_preinitialized_components.append("document_diff")
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in original.tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        config = DocumentDifferenceSettingsRecord(scope_key=p.seed.project_id, revision=1,
            payload=DocumentDifferenceSettings())
        result = compare_snapshots(old=views[0], new=views[1], policy=config.payload.policy)
        assert not result.originals_equal and result.raw.changes
        seed = DocumentDifferenceSeed(project_id=p.seed.project_id, document_id=p.seed.document_id,
            version_id=p.seed.version_id, old_snapshot=views[0].snapshot, new_snapshot=views[1].snapshot,
            config=config, python_version=platform.python_version())
        yield SimpleNamespace(base=p.base, admin_settings=p.admin_settings, settings=p.settings,
            tables=[*original.tables, *p.tables], original=original,
            store=PostgresDocumentDifferenceStore(p.settings), seed=seed, result=result,
            views=views, stream="qa:test:difference-schema:" + uuid4().hex)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in original.tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


async def submit(p, key, *, store=None, seed=None):
    fixed = seed or p.seed
    request = DocumentDifferenceTaskRequest(creation_key=key,
        old_snapshot_id=fixed.old_snapshot.id, new_snapshot_id=fixed.new_snapshot.id)
    return await (store or p.original).submit(fixed, creation_key=key,
        request_hash=PostgresDocumentDifferenceStore.request_hash(request), stream=p.stream)


def snapshot(p, claim):
    encoded = p.result.model_dump_json().encode("utf-8")
    return DocumentDifferenceSnapshot(id=str(uuid4()), task_id=claim.task.id, seed=p.seed,
        storage_uri="fixture://difference-metadata-only/" + claim.task.id,
        sha256=hashlib.sha256(encoded).hexdigest(), size_bytes=len(encoded),
        status=p.seed.new_snapshot.status, effective_policy=p.result.policy,
        summary=result_summary(p.result), warnings=p.result.warnings,
        created_at=datetime.now(timezone.utc))


@pytest.mark.asyncio
async def test_difference_readiness_preserves_both_fixed_inputs_and_runtime_resume(difference_login):
    p = difference_login
    queued = await submit(p, "original-queued")
    running = await submit(p, "original-result")
    old = await p.original.claim(p.seed.project_id, running.id, worker_id="same-worker")
    saved = snapshot(p, old)
    await p.original.save_snapshot_checkpoint(old, saved)
    completed = await submit(p, "original-completed")
    claim = await p.original.claim(p.seed.project_id, completed.id, worker_id="completed")
    final = snapshot(p, claim)
    await p.original.save_snapshot_checkpoint(claim, final)
    completed = await p.original.finish(claim)
    failed = await submit(p, "original-failed")
    claim = await p.original.claim(p.seed.project_id, failed.id, worker_id="failed")
    artifact = DocumentDifferenceFailureArtifact(storage_uri="fixture://failure-metadata-only",
        sha256=hashlib.sha256(b"original failure").hexdigest(), size_bytes=len(b"original failure"), exit_code=12)
    failed = await p.original.finish(claim, error_code="fixture_failure", failure_artifact=artifact)
    originals = await p.original.list_tasks(p.seed.project_id, p.seed.document_id)
    assert {task.status for task in originals.items} == {"queued", "running", "completed", "failed"}
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_task", (p.original._tasks,))
        assert not any(cur.fetchone().values())
    before = physical_parse(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_parse(p) == before
    assert await p.store.list_tasks(p.seed.project_id, p.seed.document_id) == originals
    assert await p.store.get_snapshot(p.seed.project_id, p.seed.document_id, final.id) == final
    assert (await p.store.get(p.seed.project_id, failed.id)).failure_artifact == artifact
    assert (await submit(p, "original-queued", store=p.store)).id == queued.id
    for task in (completed, failed):
        assert await p.store.claim(p.seed.project_id, task.id, worker_id="terminal") is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s").format(
            sql.Identifier(p.original._tasks)), (running.id,))
    resumed = await p.store.claim(p.seed.project_id, running.id, worker_id="same-worker")
    assert resumed.snapshot == saved and resumed.seed == p.seed
    assert resumed.task.attempt_no == 2 and resumed.task.deadline_at == old.task.deadline_at
    assert resumed.attempt_id != old.attempt_id and resumed.lease_token != old.lease_token
    assert resumed.task.old_snapshot_id == p.views[0].snapshot.id
    assert resumed.task.new_snapshot_id == p.views[1].snapshot.id
    before_stale = physical_parse(p)
    for operation in (p.store.heartbeat(old), p.store.save_snapshot_checkpoint(old, saved), p.store.finish(old)):
        with pytest.raises(ContinuationLeaseLostError):
            await operation
    assert physical_parse(p) == before_stale
    assert (await p.store.finish(resumed)).snapshot_id == saved.id
    assert await p.store.latest_snapshot(p.seed.project_id, p.seed.document_id, p.seed.version_id) == final
    assert (await submit(p, "runtime-new", store=p.store)).status == "queued"
    after = physical_parse(p)
    await p.store.initialize()
    assert physical_parse(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("side", ["old_snapshot", "new_snapshot"])
async def test_runtime_difference_rejects_changed_original_parse_metadata(difference_login, side):
    p = difference_login
    await p.store.initialize()
    altered = getattr(p.seed, side).model_copy(update={"sha256": "0" * 64})
    before = physical_parse(p)
    with pytest.raises(ValueError, match="固定解析快照不一致"):
        await submit(p, "altered-source", store=p.store, seed=p.seed.model_copy(update={side: altered}))
    assert physical_parse(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["outbox", "terminal"])
async def test_runtime_difference_transaction_boundaries_remain_atomic(difference_login, boundary):
    p = difference_login
    await p.store.initialize()
    if boundary == "terminal":
        task = await submit(p, "rollback-result", store=p.store)
        claim = await p.store.claim(p.seed.project_id, task.id, worker_id="runtime")
        final = snapshot(p, claim)
        await p.store.save_snapshot_checkpoint(claim, final)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        table = p.original._outbox if boundary == "outbox" else p.original._tasks
        condition = sql.SQL("stream<>{}").format(sql.Literal(p.stream)) if boundary == "outbox" else sql.SQL("status<>'completed'")
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_difference_boundary CHECK({})").format(
            sql.Identifier(table), condition))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_difference_boundary"):
        if boundary == "outbox":
            await submit(p, "rejected", store=p.store)
        else:
            await p.store.finish(claim)
    assert physical_parse(p) == before
    if boundary == "terminal":
        assert await p.store.get_snapshot(p.seed.project_id, p.seed.document_id, final.id) is None
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_difference_boundary").format(sql.Identifier(table)))
        assert (await p.store.finish(claim)).snapshot_id == final.id


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("task", "missing"), ("snapshot", "missing"), ("task", "old_snapshot_id"),
    ("task", "new_snapshot_id"), ("snapshot", "record"), ("task", "scope_key"),
])
async def test_difference_schema_contract_is_checked_without_repair(difference_login, relation, damage):
    p = difference_login
    table = p.original._tasks if relation == "task" else p.original._snapshots
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            if relation == "task":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._snapshots)))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "scope_key":
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='u'", (table,))
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(table), sql.Identifier(cur.fetchone()["conname"])))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


def test_document_difference_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["document_diff"])
    assert config.postgres_preinitialized_components == ["document_diff"]
