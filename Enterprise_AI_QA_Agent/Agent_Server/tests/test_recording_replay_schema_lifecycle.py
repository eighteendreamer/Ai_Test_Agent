"""Prepared replay storage preserves requests, reports and original fences."""
from __future__ import annotations

from datetime import UTC, datetime
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import ProgrammingError

from src.application.recorder.replay_executor import ReplayReport, ReplayStepResult
from src.application.recorder.replay_service import RecordingReplayService
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_replay_store import PostgresRecordingReplayStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.recording import RecordingReplayCommand, RecordingReplayRequest
from tests.test_recording_schema_lifecycle import (
    recording_login, physical_recordings, restricted_checkpoint_login, checkpoint_harness, harness,
    backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


def service(p, store):
    async def active(project_id):
        assert project_id == p.recording.session.project_id
    return RecordingReplayService(recordings=p.recording.original, projects=SimpleNamespace(require_active=active),
        store=store, dispatch_stream=p.stream)


@pytest_asyncio.fixture
async def replay_login(recording_login):
    recording = recording_login
    admin, runtime = recording.admin_settings, recording.settings
    table = "replay_outbox_" + uuid4().hex[:16]
    for settings in (admin, runtime):
        settings.database.postgres_task_outbox_table = table
    outbox = PostgresTaskOutbox(admin)
    await outbox.initialize()
    original, store = PostgresRecordingReplayStore(admin), PostgresRecordingReplayStore(runtime)
    await original.initialize()
    runtime.database.postgres_preinitialized_components.extend(["task_outbox", "recording_replay"])
    p = SimpleNamespace(recording=recording, admin_settings=admin, settings=runtime,
        original=original, store=store, outbox=table, stream="qa:test:replay-schema:" + uuid4().hex,
        report=ReplayReport(recording_id=recording.session.id, entry_url=recording.session.entry_url,
            finished_at=datetime.now(UTC), steps=[ReplayStepResult(seq=recording.events[0].seq,
                action="fixture", status="failed", error="Storage fixture; no browser execution")]).to_dict())
    try:
        records = []
        for label in ("pending", "completed", "failed"):
            record = await service(p, original).run(recording.session.id,
                RecordingReplayRequest(project_id=recording.session.project_id, request_id="schema-" + label))
            if label == "completed":
                record = await original.finish(record.id, report=p.report)
            elif label == "failed":
                record = await original.finish(record.id, error="Storage fixture failure")
            records.append(record)
        p.pending, p.completed, p.failed = records
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for name in (table, original._table):
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(name), sql.Identifier(recording.p.role)))
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (table,))
            p.sequence = cur.fetchone()["sequence"]
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(p.sequence)), sql.Identifier(recording.p.role)))
        yield p
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(original._table)))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))


def physical_replay(p):
    result = physical_recordings(p.recording)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in (p.original._table, p.outbox):
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
        cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(sql.Identifier(*postgres_relation_parts(p.sequence))))
        result["sequence_state"] = dict(cur.fetchone())
    return result


@pytest.mark.asyncio
async def test_replay_readiness_keeps_original_hashes_terminal_reports_and_outbox_intents(replay_login):
    p = replay_login
    before = physical_replay(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_replay", (p.original._table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_replay(p) == before
    records = await p.store.list(p.recording.session.id)
    assert {record.status for record in records} == {"running", "completed", "failed"}
    for record in (p.pending, p.completed, p.failed):
        assert await p.store.get_by_id(record.project_id, record.id) == record
        duplicate, created = await p.store.create_or_get(record)
        assert duplicate == record and not created
        assert await p.store.submit(record, stream=p.stream) == (record, False)
    assert (await p.store.get_by_id(p.completed.project_id, p.completed.id)).report == p.report
    assert await p.store.get_by_id(str(uuid4()), p.pending.id) is None
    changed = p.pending.model_copy(update={"request_hash": "different-fixture-content"})
    with pytest.raises(ValueError, match="identity reused"):
        await p.store.submit(changed, stream=p.stream)
    assert physical_replay(p) == before
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT payload FROM {} ORDER BY id").format(sql.Identifier(p.outbox)))
        commands = [RecordingReplayCommand.model_validate(row["payload"]) for row in cur.fetchall()]
    assert {command.replay_id for command in commands} == {p.pending.id, p.completed.id, p.failed.id}
    assert all(command.recording_id == p.recording.session.id and command.project_id == p.recording.session.project_id for command in commands)


@pytest.mark.asyncio
async def test_replay_runtime_preserves_claim_checkpoint_and_terminal_fences(replay_login):
    p = replay_login
    await p.store.initialize()
    assert p.store.lease_seconds == 30
    claim = await p.store.claim(p.pending.project_id, p.pending.id, worker_id="schema-owner")
    assert claim and claim.remaining_seconds > 0
    assert await p.store.claim(p.pending.project_id, p.pending.id, worker_id="schema-other") is None
    wrong = claim.model_copy(update={"worker_id": "schema-other"})
    with pytest.raises(ContinuationLeaseLostError):
        await p.store.heartbeat(wrong)
    checkpoint = {"version": 1, "steps": {}, "in_progress": {"seq": 0, "action": "click"}}
    with pytest.raises(ContinuationLeaseLostError):
        await p.store.save_checkpoint(wrong, checkpoint)
    with pytest.raises(ContinuationLeaseLostError):
        await p.store.finish_claim(wrong, report=p.report)
    await p.store.heartbeat(claim)
    saved = await p.store.save_checkpoint(claim, checkpoint)
    assert saved.checkpoint == checkpoint
    finished = await p.store.finish_claim(claim, report=p.report)
    assert finished.status == "completed" and finished.report == p.report and finished.checkpoint == checkpoint
    before = physical_replay(p)
    assert await p.store.claim(p.pending.project_id, p.pending.id, worker_id="schema-terminal") is None
    with pytest.raises(ContinuationLeaseLostError):
        await p.store.finish_claim(claim, report={"replace": True})
    assert await p.store.finish(p.pending.id, report={"replace": True}) == finished
    assert physical_replay(p) == before


@pytest.mark.asyncio
async def test_replay_runtime_submission_and_outbox_keep_original_transaction(replay_login):
    p = replay_login
    await p.store.initialize()
    before = physical_replay(p)
    # Revocation is confined to this fixture role/table. Permission rejection
    # happens before sequence defaults, so no nontransactional sequence advance.
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("REVOKE INSERT ON {} FROM {}").format(sql.Identifier(p.outbox), sql.Identifier(p.recording.p.role)))
    try:
        with pytest.raises(ProgrammingError) as denied:
            await service(p, p.store).run(p.recording.session.id,
                RecordingReplayRequest(project_id=p.recording.session.project_id, request_id="schema-atomic"))
        assert denied.value.orig.sqlstate == "42501"
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT INSERT ON {} TO {}").format(sql.Identifier(p.outbox), sql.Identifier(p.recording.p.role)))
    assert physical_replay(p) == before
    record = await service(p, p.store).run(p.recording.session.id,
        RecordingReplayRequest(project_id=p.recording.session.project_id, request_id="schema-atomic"))
    assert record.status == "running"
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT payload FROM {} WHERE event_key=%s").format(sql.Identifier(p.outbox)), ("recording-replay:" + record.id,))
        assert RecordingReplayCommand.model_validate(cur.fetchone()["payload"]).replay_id == record.id


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "request_hash", "report", "checkpoint", "attempt_no", "attempt_id",
    "worker_id", "lease_token", "lease_expires_at", "started_at", "updated_at", "primary", "request_key", "deferred"])
async def test_replay_schema_contract_is_checked_without_ddl_or_repair(replay_login, damage):
    p = replay_login
    table = p.original._table
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"primary", "request_key", "deferred"}:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s", (table, "p" if damage == "primary" else "u"))
            constraint = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(constraint)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE(recording_id,request_id) DEFERRABLE INITIALLY IMMEDIATE").format(sql.Identifier(table)))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_replay(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_replay(p) == before


def test_recording_replay_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["recording_replay"])
    assert config.postgres_preinitialized_components == ["recording_replay"]
