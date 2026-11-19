"""Prepared recorder tables keep captured events and original terminal rules."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_store import PostgresRecordingStore, RecordingEventWriteRejected
from src.schemas.recording import RecordingSession, RecordingStatus, RecorderEvent
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def recording_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    runtime = p.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    for settings in (admin, runtime):
        settings.database.postgres_recording_table = "recording_schema_" + suffix
        settings.database.postgres_recording_event_table = "recording_event_schema_" + suffix
    original, store = PostgresRecordingStore(admin), PostgresRecordingStore(runtime)
    runtime.database.postgres_preinitialized_components = ["recordings"]
    await original.initialize()
    source = Path(__file__).resolve().parents[2] / "docs/upgrade_2026-10-03/p0-recording-draft-route-http-verified"
    captured = json.loads((source / "pg-session.json").read_text(encoding="utf-8"))
    raw_events = json.loads((source / "pg-events.json").read_text(encoding="utf-8"))
    session = RecordingSession.model_validate(captured)
    events = [RecorderEvent.model_validate(value) for value in raw_events]
    assert session.status == RecordingStatus.completed and session.step_count == len(events) == 8
    try:
        # Import the original terminal snapshot directly; never reopen a
        # completed recording merely to replay its historical events.
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            columns = tuple(captured)
            cur.execute(sql.SQL("INSERT INTO {} ({}) VALUES ({})").format(
                sql.Identifier(original._session_table), sql.SQL(",").join(map(sql.Identifier, columns)),
                sql.SQL(",").join(sql.SQL("%s::jsonb" if name in {"metadata", "finalize_metrics"} else "%s") for name in columns)),
                tuple(json.dumps(captured[name], ensure_ascii=False) if name in {"metadata", "finalize_metrics"}
                    else captured[name] for name in columns))
            for event in raw_events:
                cur.execute(sql.SQL("INSERT INTO {} (id,recording_id,seq,type,timestamp,payload,screenshot_ref) "
                    "VALUES (%s,%s,%s,%s,%s,%s::jsonb,%s)").format(sql.Identifier(original._event_table)),
                    (str(uuid4()), session.id, event["seq"], event["type"], event["timestamp"],
                        json.dumps(event, ensure_ascii=False), event.get("screenshot_ref")))
            for table in (original._session_table, original._event_table):
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE,DELETE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, original=original, store=store,
            session=session, events=events, raw_events=raw_events, tables=[original._event_table, original._session_table])
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in (original._event_table, original._session_table):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_recordings(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


@pytest.mark.asyncio
async def test_recording_readiness_keeps_original_terminal_snapshot_and_eight_captured_events(recording_login):
    p = recording_login
    before = physical_recordings(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'TRUNCATE') AS truncate_recordings", (p.original._session_table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_recordings(p) == before
    assert await p.store.get_session(p.session.id) == p.session
    assert await p.store.get_events(p.session.id) == p.events
    assert await p.store.list_sessions(project_id=p.session.project_id, session_id=p.session.session_id) == [p.session]
    assert await p.store.count_sessions(project_id=p.session.project_id, session_id=p.session.session_id) == 1
    assert await p.store.count_sessions(project_id=str(uuid4())) == 0
    assert await p.store.get_session("missing-recording") is None
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT payload FROM {} WHERE recording_id=%s ORDER BY seq").format(
            sql.Identifier(p.store._event_table)), (p.session.id,))
        assert [row["payload"] for row in cur.fetchall()] == p.raw_events
    with pytest.raises(RecordingEventWriteRejected, match="recording_terminal"):
        await p.store.append_events(p.session.id, p.events)
    await p.store.update_status(p.session.id, RecordingStatus.active)
    await p.store.discard_session(p.session.id)
    assert physical_recordings(p) == before


@pytest.mark.asyncio
async def test_recording_runtime_keeps_event_deduplication_and_terminal_state(recording_login):
    p = recording_login
    await p.store.initialize()
    session = await p.store.create_session(RecordingSession(project_id=p.session.project_id,
        entry_url=p.session.entry_url, status=RecordingStatus.active, session_id="schema-new-session"))
    acks = await asyncio.gather(*(p.store.append_events(session.id, p.events + [p.events[0]]) for _ in range(3)))
    assert sum(ack.accepted for ack in acks) == 8 and sum(ack.duplicates for ack in acks) == 19
    assert (await p.store.get_session(session.id)).step_count == 8
    assert await p.store.get_events(session.id) == p.events
    assert (await p.store.append_events(session.id, [])).accepted == 0
    assert await p.store.count_sessions(session_id="schema-new-session") == 1
    terminal = await p.store.update_status(session.id, RecordingStatus.completed, finalize_metrics={"fixture": True})
    before = physical_recordings(p)
    with pytest.raises(RecordingEventWriteRejected, match="recording_terminal"):
        await p.store.append_events(session.id, p.events)
    assert await p.store.update_status(session.id, RecordingStatus.active) == terminal
    with pytest.raises(RecordingEventWriteRejected, match="recording_missing"):
        await p.store.append_events("missing-recording", p.events)
    assert physical_recordings(p) == before


@pytest.mark.asyncio
async def test_recording_runtime_original_unbound_launch_recovery_is_scoped(recording_login):
    p = recording_login
    await p.store.initialize()
    sessions = []
    for metadata in ({"browser_lease_namespace": "schema", "browser_host_id": "owned"},
        {"browser_lease_namespace": "other", "browser_host_id": "owned"},
        {"browser_lease_namespace": "schema", "browser_host_id": "owned", "browser_allocation_id": "bound"}):
        sessions.append(await p.store.create_session(RecordingSession(project_id=p.session.project_id,
            entry_url=p.session.entry_url, driver_kind="playwright-managed", metadata=metadata)))
    # Deliberate expiry injection for these three new fixture records only;
    # original runtime lease/timeouts and captured terminal record stay intact.
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET launch_expires_at=clock_timestamp()-INTERVAL '1 second' WHERE id=ANY(%s)").format(
            sql.Identifier(p.store._session_table)), ([session.id for session in sessions],))
    assert await p.store.recover_unbound_launches(namespace="schema", host_id="owned", limit=1) == 1
    recovered = await p.store.get_session(sessions[0].id)
    assert recovered.status == RecordingStatus.failed and recovered.finalize_metrics["failure_reason"] == "browser_launch_expired"
    other_sessions = [await p.store.get_session(session.id) for session in sessions[1:]]
    assert all(session.status == RecordingStatus.launching for session in other_sessions)
    assert await p.store.recover_unbound_launches(namespace="schema", host_id="owned", limit=1) == 0
    assert await p.store.get_session(p.session.id) == p.session
    assert await p.store.get_events(p.session.id) == p.events


@pytest.mark.asyncio
async def test_recording_runtime_discard_keeps_events_and_delete_only_removes_requested_fixture(recording_login):
    p = recording_login
    await p.store.initialize()
    session = await p.store.create_session(RecordingSession(project_id=p.session.project_id,
        entry_url=p.session.entry_url, status=RecordingStatus.active))
    await p.store.append_events(session.id, p.events)
    assert (await p.store.discard_session(session.id)).status == RecordingStatus.discarded
    assert await p.store.get_events(session.id) == p.events
    assert await p.store.delete_session(session.id)
    assert not await p.store.delete_session(session.id)
    assert await p.store.get_session(session.id) is None and await p.store.get_events(session.id) == []
    assert await p.store.get_session(p.session.id) == p.session and await p.store.get_events(p.session.id) == p.events


DAMAGE = [("_session_table", name) for name in ("missing", "launch_expires_at", "metadata", "session_id", "finalize_metrics", "primary", "deferred")] + [
    ("_event_table", name) for name in ("missing", "seq", "payload", "screenshot_ref", "primary", "event_key", "deferred")]


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,damage", DAMAGE)
async def test_recording_schema_contract_is_checked_without_ddl_or_repair(recording_login, attribute, damage):
    p = recording_login
    table = getattr(p.original, attribute)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"primary", "event_key", "deferred"}:
            event_key = attribute == "_event_table" and damage in {"event_key", "deferred"}
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s", (table, "u" if event_key else "p"))
            constraint = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(constraint)))
            if damage == "deferred":
                definition = "UNIQUE (recording_id,seq)" if event_key else "PRIMARY KEY (id)"
                cur.execute(sql.SQL("ALTER TABLE {} ADD " + definition + " DEFERRABLE INITIALLY IMMEDIATE").format(sql.Identifier(table)))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_recordings(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_recordings(p) == before


def test_recordings_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["recordings"])
    assert config.postgres_preinitialized_components == ["recordings"]
