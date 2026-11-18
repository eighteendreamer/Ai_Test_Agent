"""A real runtime login preserves durable outbox state and original Redis relay."""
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
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def outbox_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    suffix = uuid4().hex[:12]
    admin = p.h.settings.model_copy(deep=True)
    table = "outbox_schema_" + suffix
    admin.database.postgres_task_outbox_table = table
    # This fixture preserves an active original claim while readiness runs.
    admin.orchestration.task_outbox_lease_seconds = 300
    admin.orchestration.task_outbox_retry_seconds = 300
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_task_outbox_table = table
    runtime.database.postgres_preinitialized_components = ["task_outbox"]
    runtime.orchestration.task_outbox_lease_seconds = 300
    runtime.orchestration.task_outbox_retry_seconds = 300
    original = PostgresTaskOutbox(admin)
    stream = "qa:test:outbox-schema:" + suffix
    queue = RedisTaskQueue(admin.database.redis_url, stream=stream, group="outbox-schema", retention_seconds=0)
    await queue.connect(create_group=False)
    sequence = None
    try:
        assert not await queue._client.exists(stream, stream + ":dead_letter")
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            assert cur.fetchone()["relation"] is None
        await original.initialize()
        published = await original.ensure(event_key="original-published", stream=stream,
            payload={"task_id": "original-published", "zero": 0, "flag": False, "empty": None})
        assert await original.relay_once(queue) == 1, "The baseline terminal row must have a real Redis publication"
        claimed = await original.ensure(event_key="original-claimed", stream=stream, payload={"task_id": "original-claimed"})
        claims = await original.claim(limit=1, relay_id="original-relay", stream=stream)
        assert [r.id for r in claims] == [claimed.id]
        ready = await original.ensure(event_key="original-ready", stream=stream,
            payload={"task_id": "original-ready", "nested": {"zero": 0, "flag": False, "empty": None}})
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (table,))
            sequence = cur.fetchone()["sequence"]
            assert sequence
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin=admin, settings=runtime, table=table, sequence=sequence,
            stream=stream, queue=queue, original=original, store=PostgresTaskOutbox(runtime),
            published=published, claimed=claimed, ready=ready)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is not None:
                cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(sql.Identifier(table), sql.Identifier(p.role)))
            if sequence:
                cur.execute("SELECT to_regclass(%s) AS relation", (sequence,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON SEQUENCE {} FROM {}").format(
                        sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.role)))
        await queue._client.delete(stream, stream + ":dead_letter")
        await queue.close()


def physical_outbox(h):
    structure = _postgres_schema(h.admin)["tables"].get(h.table)
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s)::oid AS oid", (h.table,))
        oid = cur.fetchone()["oid"]
        rows = {}
        if oid is not None:
            cur.execute(sql.SQL("SELECT id,row_to_json(t)::text AS value FROM {} t ORDER BY id").format(sql.Identifier(h.table)))
            rows = {r["id"]: hashlib.sha256(r["value"].encode()).hexdigest() for r in cur.fetchall()}
        cur.execute("SELECT oid,relacl FROM pg_class WHERE oid=to_regclass(%s)", (h.sequence,))
        sequence = cur.fetchone()
        state = None
        if sequence is not None:
            cur.execute(sql.SQL("SELECT last_value,is_called FROM {}").format(
                sql.Identifier(*postgres_relation_parts(h.sequence))))
            state = dict(cur.fetchone())
        owned = None
        if oid:
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (h.table,))
            owned = cur.fetchone()["sequence"]
    return (oid, structure, rows), (dict(sequence) if sequence else None, state, owned)


@pytest.mark.asyncio
async def test_preinitialized_outbox_preserves_original_rows_and_relays_only_ready_work(outbox_login):
    h = outbox_login
    before = physical_outbox(h)
    delivered = await h.queue._client.xrange(h.stream)
    await h.store.initialize()
    await h.store.initialize()
    assert physical_outbox(h) == before, "Readiness changed rows, claims, schema, or sequence values"
    assert await h.queue._client.xrange(h.stream) == delivered
    assert await h.store.pending_counts(streams=[h.stream]) == {h.stream: 2}
    repeated = await h.store.ensure(event_key=h.ready.event_key, stream=h.stream, payload={"task_id": "must-not-replace"})
    assert repeated.id == h.ready.id and repeated.payload == h.ready.payload
    assert physical_outbox(h)[0] == before[0]
    assert await h.store.relay_once(h.queue) == 1
    rows = await h.queue._client.xrange(h.stream)
    assert [json.loads(fields["payload"]) for _, fields in rows] == [h.published.payload, h.ready.payload]
    persisted = physical_outbox(h)
    assert await h.store.relay_once(h.queue) == 0
    assert await h.queue._client.xrange(h.stream) == rows
    assert physical_outbox(h) == persisted
    assert persisted[0][2][h.published.id] == before[0][2][h.published.id]
    assert persisted[0][2][h.claimed.id] == before[0][2][h.claimed.id]
    assert await h.store.enqueue(event_key="new-runtime", stream=h.stream, payload={"task_id": "new-runtime"})
    assert await h.store.relay_once(h.queue) == 1
    assert len(await h.queue._client.xrange(h.stream)) == 3
    assert physical_outbox(h)[0][:2] == before[0][:2]


@pytest.mark.asyncio
async def test_preinitialized_outbox_keeps_original_claim_and_failure_backoff(outbox_login):
    h = outbox_login
    await h.store.initialize()
    before = physical_outbox(h)
    claims = await h.store.claim(limit=10, relay_id="new-relay", stream=h.stream)
    assert [r.id for r in claims] == [h.ready.id]
    claimed = physical_outbox(h)
    assert not await h.store.mark_published(h.ready.id, relay_id="wrong-relay")
    assert physical_outbox(h) == claimed
    assert await h.store.mark_failed(h.ready.id, error="owned-test-failure", relay_id="new-relay")
    failed = physical_outbox(h)
    assert await h.store.claim(limit=10, relay_id="third-relay", stream=h.stream) == []
    assert physical_outbox(h) == failed
    assert failed[0][2][h.claimed.id] == before[0][2][h.claimed.id]
    assert failed[0][2][h.published.id] == before[0][2][h.published.id]
    assert await h.store.pending_counts(streams=[h.stream]) == {h.stream: 2}
    assert len(await h.queue._client.xrange(h.stream)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "column", "primary", "event_key", "default", "ownership", "privilege"])
async def test_outbox_preinitialized_contract_damage_is_not_repaired(outbox_login, damage):
    h = outbox_login
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(h.table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN claimed_until").format(sql.Identifier(h.table)))
        elif damage in {"primary", "event_key"}:
            kind = "p" if damage == "primary" else "u"
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s", (h.table, kind))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(h.table), sql.Identifier(name)))
        elif damage == "default":
            cur.execute(sql.SQL("ALTER TABLE {} ALTER COLUMN id SET DEFAULT 0").format(sql.Identifier(h.table)))
        elif damage == "ownership":
            cur.execute(sql.SQL("ALTER SEQUENCE {} OWNED BY NONE").format(
                sql.Identifier(*postgres_relation_parts(h.sequence))))
        else:
            cur.execute(sql.SQL("REVOKE USAGE ON SEQUENCE {} FROM {}").format(
                sql.Identifier(*postgres_relation_parts(h.sequence)), sql.Identifier(h.p.role)))
    before = physical_outbox(h)
    delivered = await h.queue._client.xrange(h.stream)
    with pytest.raises(ValueError, match="preinitialized"):
        await h.store.initialize()
    assert physical_outbox(h) == before
    assert await h.queue._client.xrange(h.stream) == delivered


def test_task_outbox_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["task_outbox"])
    assert config.postgres_preinitialized_components == ["task_outbox"]
