"""Session history and sequence provenance under a real preinitialized login."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta, timezone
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
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.session_message_order import require_context_message_order
from src.schemas.session import ChatMessage, ExecutionEvent, MessageRole, SessionSnapshot, ToolApprovalRequest, ToolApprovalStatus
from tests.test_framework_context_transcript import context_case
from tests.test_project_schema_lifecycle import (
    project_login, restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def session_login(project_login, request):
    h = project_login
    suffix = uuid4().hex[:12]
    admin = h.admin.model_copy(deep=True)
    runtime = h.settings.model_copy(deep=True)
    tables = {}
    for kind in ("session", "message", "event", "snapshot", "approval"):
        table = "session_schema_" + kind + "_" + suffix
        tables[kind] = table
        setattr(admin.database, "postgres_" + kind + "_table", table)
        setattr(runtime.database, "postgres_" + kind + "_table", table)
    runtime.database.postgres_preinitialized_components = ["projects", "sessions"]
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        for table in tables.values():
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            assert cur.fetchone()["relation"] is None
    original = PostgresSessionStore(admin)
    await original.initialize()
    session, _, _ = context_case()
    session.id = "session-schema-" + suffix
    session.project_id = h.project.id
    # The seven-row equal clock is the retained section-134 failure sample.
    clock = datetime.fromisoformat("2026-10-30T14:14:55.405576").replace(tzinfo=timezone.utc)
    for message in session.messages:
        message.created_at = clock
    legacy = getattr(request, "param", "known") == "legacy"
    if legacy:
        session.unsequenced_message_ids = frozenset(item.id for item in session.messages)
    await original.save_session(session)
    event = ExecutionEvent(id="original-event", type="schema.original", session_id=session.id,
        timestamp=clock, payload={"retained": True})
    await original.append_event(session.id, event)
    snapshot = SessionSnapshot(id="original-snapshot", session_id=session.id,
        version=1, stage="waiting_approval", created_at=clock, graph_state={"retained": ["original"]})
    await original.save_snapshot(session.id, snapshot)
    approval = ToolApprovalRequest(id="original-approval", session_id=session.id,
        tool_key="retained-tool", tool_name="Retained tool", reason="Original pending decision", created_at=clock)
    await original.save_approval(session.id, approval)
    # The store's existing public read contract normalizes UTC to naive UTC.
    # Compare its actual pre-switch output, plus the physical row digest below.
    retained_event, = await original.list_events(session.id)
    retained_snapshot, = await original.list_snapshots(session.id)
    retained_approval, = await original.list_approvals(session.id)
    sequences = {}
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables.values():
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(h.p.role)))
            for kind, column in (("message", "message_sequence"), ("event", "event_sequence")):
                cur.execute("SELECT pg_get_serial_sequence(%s,%s) AS sequence", (tables[kind], column))
                sequence = cur.fetchone()["sequence"]
                assert sequence is not None
                sequences[kind] = sequence
                cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                    sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(h.p.role)))
        yield SimpleNamespace(h=h, admin=admin, settings=runtime, tables=tables, sequences=sequences,
            original=original, store=PostgresSessionStore(runtime), session_id=session.id, legacy=legacy,
            clock=clock, event=retained_event, snapshot=retained_snapshot, approval=retained_approval)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables.values():
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(sql.Identifier(table), sql.Identifier(h.p.role)))
            for sequence in sequences.values():
                cur.execute("SELECT to_regclass(%s) AS relation", (sequence,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                        sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(h.p.role)))


def physical_sessions(p):
    schema = _postgres_schema(p.admin)["tables"]
    result = {}
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        for table in p.tables.values():
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid is not None:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = (oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
        sequences = {}
        for kind, name in p.sequences.items():
            cur.execute("SELECT oid,relacl FROM pg_class WHERE oid=to_regclass(%s)", (name,))
            relation = cur.fetchone()
            oid = relation["oid"] if relation else None
            state = None
            if oid is not None:
                cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(
                    sql.Identifier(*postgres_relation_parts(name))))
                state = dict(cur.fetchone())
            cur.execute("SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass(%s) "
                "AND attname=%s AND NOT attisdropped", (p.tables[kind], kind + "_sequence"))
            owned = None
            if cur.fetchone() is not None:
                cur.execute("SELECT pg_get_serial_sequence(%s,%s) AS owned", (p.tables[kind], kind + "_sequence"))
                owned = cur.fetchone()["owned"]
            sequences[name] = (oid, state, relation["relacl"] if relation else None, owned)
    return result, sequences


@pytest.mark.asyncio
@pytest.mark.parametrize("session_login", ["known", "legacy"], indirect=True)
async def test_preinitialized_session_preserves_history_approvals_and_sequence_values(session_login):
    p = session_login
    before = physical_sessions(p)
    stored = await p.original.get_session(p.session_id)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_sessions(p) == before, "Readiness changed rows, structure, or consumed sequence values"
    actual = await p.store.get_session(p.session_id)
    assert actual == stored and actual.state_revision == stored.state_revision
    assert actual.unsequenced_message_ids == stored.unsequenced_message_ids
    assert await p.store.list_events(p.session_id) == [p.event]
    assert await p.store.list_snapshots(p.session_id) == [p.snapshot]
    assert await p.store.list_approvals(p.session_id) == [p.approval]
    if p.legacy:
        assert actual.unsequenced_message_ids == frozenset(item.id for item in actual.messages)
        with pytest.raises(ValueError, match="message order requires explicit migration"):
            require_context_message_order(actual)
    else:
        assert [m.id for m in actual.messages] == [m.id for m in context_case()[0].messages]
        assert not actual.unsequenced_message_ids
    old_messages = deepcopy(actual.messages)
    actual.messages.append(ChatMessage(id="new-message", role=MessageRole.user, content="New retained input",
        created_at=p.clock + timedelta(seconds=1)))
    await p.store.save_session(actual)
    new_event = ExecutionEvent(id="new-event", type="schema.new", session_id=p.session_id, timestamp=p.clock)
    await p.store.append_event(p.session_id, new_event)
    await p.store.append_event(p.session_id, new_event)
    assert [e.id for e in await p.store.list_events(p.session_id)] == ["original-event", "new-event"]
    saved = await p.store.get_session(p.session_id)
    assert saved.messages[-1].id == "new-message"
    assert {m.id: m for m in saved.messages[:-1]} == {m.id: m for m in old_messages}
    if not p.legacy:
        assert saved.messages[:-1] == old_messages
    assert saved.unsequenced_message_ids == stored.unsequenced_message_ids
    approved = await p.store.resolve_approval(p.session_id, p.approval.id, ToolApprovalStatus.approved)
    assert approved.status == ToolApprovalStatus.approved
    assert await p.store.resolve_approval(p.session_id, p.approval.id, ToolApprovalStatus.approved) == approved
    assert await p.store.list_snapshots(p.session_id) == [p.snapshot]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,column", [
    ("session", "state_revision"), ("message", "message_sequence"), ("event", "event_sequence"),
    ("snapshot", "graph_state"), ("approval", "metadata"), ("snapshot", None),
])
async def test_session_missing_contract_is_not_repaired(session_login, kind, column):
    p = session_login
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        if column is None:
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[kind])))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.tables[kind]), sql.Identifier(column)))
    before = physical_sessions(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_sessions(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,column", [
    ("message", "message_sequence"), ("event", "event_sequence"), ("snapshot", "version"),
])
async def test_session_order_uniqueness_is_required_without_repair(session_login, kind, column):
    p = session_login
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT n.nspname,c.relname,con.conname FROM pg_index i "
            "JOIN pg_class c ON c.oid=i.indexrelid JOIN pg_namespace n ON n.oid=c.relnamespace "
            "LEFT JOIN pg_constraint con ON con.conindid=i.indexrelid "
            "WHERE i.indrelid=to_regclass(%s) AND i.indisunique AND i.indnkeyatts=2 "
            "AND i.indkey[0]=(SELECT attnum FROM pg_attribute WHERE attrelid=i.indrelid AND attname='session_id') "
            "AND i.indkey[1]=(SELECT attnum FROM pg_attribute WHERE attrelid=i.indrelid AND attname=%s)",
            (p.tables[kind], column))
        index = cur.fetchone()
        assert index is not None
        if index["conname"]:
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.tables[kind]), sql.Identifier(index["conname"])))
        else:
            cur.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(index["nspname"], index["relname"])))
    before = physical_sessions(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_sessions(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,damage", [
    ("message", "default"), ("event", "default"), ("message", "ownership"), ("event", "privilege"),
])
async def test_session_serial_contract_is_read_only_and_does_not_consume_nextval(session_login, kind, damage):
    p = session_login
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        if damage == "default":
            cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN {} SET DEFAULT 0").format(
                sql.Identifier(p.tables[kind]), sql.Identifier(kind + "_sequence")))
        elif damage == "ownership":
            cur.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY NONE").format(
                sql.Identifier(*postgres_relation_parts(p.sequences[kind]))))
        else:
            cur.execute(sql.SQL("REVOKE USAGE ON SEQUENCE {} FROM {}").format(
                sql.Identifier(*postgres_relation_parts(p.sequences[kind])), sql.Identifier(p.h.p.role)))
    before = physical_sessions(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_sessions(p) == before


@pytest.mark.asyncio
async def test_serial_update_privilege_is_also_a_valid_nextval_capability(session_login):
    p = session_login
    with postgres_connect(p.admin) as conn, conn.cursor() as cur:
        for sequence in p.sequences.values():
            relation = sql.Identifier(*postgres_relation_parts(sequence))
            cur.execute(sql.SQL("REVOKE USAGE ON SEQUENCE {} FROM {}").format(relation, sql.Identifier(p.h.p.role)))
            cur.execute(sql.SQL("GRANT UPDATE ON SEQUENCE {} TO {}").format(relation, sql.Identifier(p.h.p.role)))
    before = physical_sessions(p)
    await p.store.initialize()
    assert physical_sessions(p) == before
    actual = await p.store.get_session(p.session_id)
    actual.messages.append(ChatMessage(id="update-privilege", role=MessageRole.user, content="Sequence capability",
        created_at=p.clock + timedelta(seconds=1)))
    await p.store.save_session(actual)
    await p.store.append_event(p.session_id, ExecutionEvent(
        id="update-privilege-event", type="schema.sequence", session_id=p.session_id, timestamp=p.clock))
    assert (await p.store.get_session(p.session_id)).messages[-1].id == "update-privilege"
    assert [event.id for event in await p.store.list_events(p.session_id)][-1] == "update-privilege-event"


def test_sessions_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["projects", "sessions"])
    assert config.postgres_preinitialized_components == ["projects", "sessions"]
