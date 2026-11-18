"""Preinitialized AgentTask state, native uniqueness and owner migration bounds."""
from __future__ import annotations

from dataclasses import replace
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
from src.runtime.framework_approval_journal import framework_approval_tables
from src.runtime.framework_message_stages import message_stage_table
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.runtime.postgres_session_store import PostgresSessionStore
from src.schemas.session import SessionStatus
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def task_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    h = p.h
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_preinitialized_components = ["agent_tasks"]
    links, decisions = framework_approval_tables(h.settings)
    tables = {"tasks": h.settings.database.postgres_agent_task_table,
        "attempts": h.settings.database.postgres_agent_attempt_table,
        "owners": runtime_owner_table(h.settings), "links": links, "decisions": decisions,
        "stages": message_stage_table(h.settings)}
    all_tables = list(dict.fromkeys([*tables.values(), *(
        getattr(h.settings.database, "postgres_" + name + "_table")
        for name in ("session", "message", "event", "snapshot", "approval", "task_outbox"))]))
    sequences = []
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in all_tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
            for table, column in ((tables["tasks"], "sequence"),
                (h.settings.database.postgres_message_table, "message_sequence"),
                (h.settings.database.postgres_event_table, "event_sequence"),
                (h.settings.database.postgres_task_outbox_table, "id")):
                cur.execute("SELECT pg_get_serial_sequence(%s,%s) AS sequence", (table, column))
                sequence = cur.fetchone()["sequence"]
                assert sequence
                sequences.append(sequence)
                cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                    sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        sessions = PostgresSessionStore(runtime)
        yield SimpleNamespace(p=p, h=h, settings=runtime, tables=tables, all_tables=all_tables,
            sequences=sequences, sessions=sessions, store=PostgresAgentTaskStore(runtime, sessions))
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in all_tables:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(sql.Identifier(table), sql.Identifier(p.role)))
            for sequence in sequences:
                cur.execute("SELECT to_regclass(%s) AS relation", (sequence,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                        sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))


def physical_tasks(p):
    schema = _postgres_schema(p.h.settings)["tables"]
    result = {}
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        for table in p.all_tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [r["value"] for r in cur.fetchall()]
            result[table] = (oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
        sequences = {}
        for sequence in p.sequences:
            cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(
                sql.Identifier(*postgres_relation_parts(sequence))))
            sequences[sequence] = dict(cur.fetchone())
    return result, sequences


@pytest.mark.asyncio
async def test_preinitialized_agent_tasks_preserve_history_and_capture_new_original_owner(task_login):
    p = task_login
    before = physical_tasks(p)
    original = await p.h.tasks.get(p.h.owner.id)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_tasks(p) == before, "Readiness ran migration, changed a row, or consumed a sequence"
    assert await p.store.get(original.id) == original
    seed = await p.h.store.get_session(p.h.session_id)
    session = replace(seed, id=str(uuid4()), title="Runtime task schema", status=SessionStatus.idle,
        metadata={}, messages=[], event_count=0, snapshot_count=0, state_revision=0)
    await p.sessions.save_session(session)
    scoped = SimpleNamespace(session_id=session.id)
    binding = make_binding(session.id, "schema-turn-" + uuid4().hex)
    command, payload, message = make_command(scoped, binding), make_payload(), make_message(scoped, binding)
    task = await p.store.submit_v2(command, payload, message, idempotency_key="runtime-original")
    repeated = await p.store.submit_v2(command, payload, message, idempotency_key="runtime-original")
    assert repeated.id == task.id and repeated.runtime_binding == binding
    claimed = await p.store.claim(task.id, worker_id="runtime-schema", expected_binding=binding)
    assert claimed.runtime_owner.owner_epoch == 1 and claimed.runtime_owner.binding == binding
    assert claimed.runtime_owner.attempt_id == claimed.attempt_id
    current = physical_tasks(p)
    await p.store.initialize()
    assert physical_tasks(p) == current
    assert (await p.store.get(task.id)).status == "claimed"
    assert await p.h.tasks.get(original.id) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,column", [
    ("tasks", "runtime_binding"), ("attempts", "lease_token"), ("owners", "owner_epoch"),
    ("links", "link"), ("decisions", "proof"), ("stages", "record"), ("stages", None),
])
async def test_agent_task_preinitialized_missing_relation_contract_is_not_repaired(task_login, kind, column):
    p = task_login
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if column is None:
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[kind])))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.tables[kind]), sql.Identifier(column)))
    before = physical_tasks(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_tasks(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,keys", [
    ("tasks", ["session_id", "idempotency_key"]), ("attempts", ["task_id", "attempt_no"]),
    ("owners", ["thread_id"]), ("links", ["binding_id", "checkpoint_ns", "source_message_id", "tool_call_id"]),
    ("decisions", ["approval_id"]), ("stages", ["binding_id"]),
])
async def test_agent_task_preinitialized_unique_contract_is_not_repaired(task_login, kind, keys):
    p = task_login
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT c.conname FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) "
            "AND c.contype='u' AND (SELECT array_agg(a.attname::text ORDER BY k.position) "
            "FROM unnest(c.conkey) WITH ORDINALITY k(number,position) "
            "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.number)=%s::text[]",
            (p.tables[kind], keys))
        name = cur.fetchone()["conname"]
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(p.tables[kind]), sql.Identifier(name)))
    before = physical_tasks(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_tasks(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["message_missing", "approval_missing", "message_narrow", "message_deferred"])
async def test_native_task_partial_uniqueness_is_required_without_ddl(task_login, damage):
    p = task_login
    suffix = "_v2_approval_idx" if damage == "approval_missing" else "_v2_initial_turn_idx"
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(p.tables["tasks"] + suffix)))
        if damage == "message_narrow":
            cur.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (session_id,turn_id) WHERE "
                "runtime_binding IS NOT NULL AND operation='message' AND status='queued'").format(
                    sql.Identifier("narrow_" + uuid4().hex[:12]), sql.Identifier(p.tables["tasks"])))
        elif damage == "message_deferred":
            cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} UNIQUE (session_id,turn_id) DEFERRABLE").format(
                sql.Identifier(p.tables["tasks"]), sql.Identifier("deferred_" + uuid4().hex[:12])))
    before = physical_tasks(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_tasks(p) == before


@pytest.mark.asyncio
async def test_native_partial_uniqueness_accepts_renamed_equivalent_postgres_predicate(task_login):
    p = task_login
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP INDEX {}").format(sql.Identifier(p.tables["tasks"] + "_v2_initial_turn_idx")))
        cur.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (turn_id,session_id) "
            "WHERE operation IN ('message') AND runtime_binding IS NOT NULL").format(
                sql.Identifier("Equivalent.Native " + uuid4().hex[:12]), sql.Identifier(p.tables["tasks"])))
    before = physical_tasks(p)
    await p.store.initialize()
    assert physical_tasks(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "mismatch"])
async def test_runtime_owner_consistency_is_verified_without_backfill_or_rebinding(task_login, damage):
    p = task_login
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DELETE FROM {} WHERE binding_id=%s").format(sql.Identifier(p.tables["owners"])),
                (p.h.binding.binding_id,))
        else:
            cur.execute(sql.SQL("UPDATE {} SET runtime_binding=%s::jsonb WHERE binding_id=%s").format(
                sql.Identifier(p.tables["owners"])),
                (p.h.binding.model_copy(update={"prompt_version": "changed"}).model_dump_json(), p.h.binding.binding_id))
    before = physical_tasks(p)
    with pytest.raises(ValueError, match="preinitialized|disagree"):
        await p.store.initialize()
    assert physical_tasks(p) == before
    if damage == "missing":
        # The original maintenance migration remains explicit and available.
        await p.h.tasks.initialize()
        repaired = physical_tasks(p)
        await p.store.initialize()
        assert physical_tasks(p) == repaired


@pytest.mark.asyncio
async def test_agent_task_sequence_default_is_verified_without_consuming_values(task_login):
    p = task_login
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN sequence SET DEFAULT 0").format(sql.Identifier(p.tables["tasks"])))
    before = physical_tasks(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_tasks(p) == before


def test_agent_tasks_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["agent_tasks"])
    assert config.postgres_preinitialized_components == ["agent_tasks"]
