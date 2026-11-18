"""Readiness preserves compaction claims, original watermarks and cache repair."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_hot_memory_store import RedisHotMemoryStore
from src.runtime.compaction_worker import CompactionWorker
from src.runtime.postgres_compaction_record_store import PostgresCompactionRecordStore
from src.schemas.session import ExecutionEvent
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def compaction_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    settings = p.h.settings.model_copy(deep=True)
    table = "compaction_schema_" + uuid4().hex[:16]
    settings.database.postgres_compaction_table = table
    admin = PostgresCompactionRecordStore(settings, lease_seconds=300)
    await admin.initialize()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.postgres_compaction_table = table
    runtime.database.postgres_preinitialized_components = ["compaction_records"]
    event_table = settings.database.postgres_event_table
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                sql.Identifier(table), sql.Identifier(p.role)))
            cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(
                sql.Identifier(event_table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, settings=runtime, admin_settings=settings, admin=admin, table=table,
            event_table=event_table, store=PostgresCompactionRecordStore(runtime, lease_seconds=300))
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))
            cur.execute(sql.SQL("REVOKE SELECT ON {} FROM {}").format(
                sql.Identifier(event_table), sql.Identifier(p.role)))


def physical_compaction(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in (p.table, p.event_table):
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
async def test_compaction_readiness_preserves_claims_watermark_and_repairs_only_original_hot_cursor(compaction_login):
    if os.environ.get("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires live Redis")
    p = compaction_login
    h = p.p.h
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_record", (p.table,))
        assert not any(cur.fetchone().values())
    hot = RedisHotMemoryStore(p.settings.database.redis_url, ttl_seconds=86400)
    await hot.connect()
    prefix = f"qa:session:{h.session_id}:"
    assert not [key async for key in hot._client.scan_iter(match=prefix + "*")]
    try:
        events = []
        for role in ("user", "assistant"):
            event = ExecutionEvent(id="schema-event-" + uuid4().hex, type="message",
                session_id=h.session_id, timestamp=datetime.now(timezone.utc),
                payload={"role": role, "content": "compaction schema fixture"})
            await h.store.append_event(h.session_id, event)
            await hot.append_event(h.session_id, event.model_dump(mode="json"))
            events.append(event)
        last = events[-1].id
        completed_key = f"{h.session_id}:{last}:v1"
        running_key, failed_key = "running-" + uuid4().hex, "failed-" + uuid4().hex
        for key in (completed_key, running_key, failed_key):
            assert await p.admin.begin(compaction_key=key, session_id=h.session_id,
                last_event_id=last, compression_version="v1", owner_id="original")
        assert await p.admin.complete(completed_key, ["original-memory"], owner_id="original")
        assert await p.admin.fail(failed_key, "controlled_compaction_failure", owner_id="original")
        completed = await p.admin.get(completed_key)
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT event_sequence FROM {} WHERE session_id=%s AND id=%s").format(
                sql.Identifier(p.event_table)), (h.session_id, last))
            assert completed.last_compacted_event_sequence == cur.fetchone()["event_sequence"]
        backlog = await p.admin.uncompacted_event_count()
        before = physical_compaction(p)
        hot_before = await hot.list_events(h.session_id)
        await p.store.initialize()
        await p.store.initialize()
        assert physical_compaction(p) == before
        assert await hot.list_events(h.session_id) == hot_before
        assert await p.store.uncompacted_event_count() == backlog
        assert await p.store.get(completed_key) == completed
        assert not await p.store.begin(compaction_key=running_key, session_id=h.session_id,
            last_event_id=last, compression_version="v1", owner_id="foreign")
        assert not await p.store.renew(running_key, owner_id="foreign")
        assert not await p.store.complete(running_key, ["foreign"], owner_id="foreign")
        assert physical_compaction(p) == before
        class Memory:
            async def write_turn_memory(self, **kwargs):
                pytest.fail("An already committed compaction was compressed again")
        worker = CompactionWorker(hot_memory_store=hot, memory_runtime_service=Memory(),
            record_store=p.store, owner_id="runtime")
        assert await worker.compact_session(session_id=h.session_id, turn_id="schema-repair", trace_id="schema")
        assert await hot.list_events(h.session_id) == []
        assert physical_compaction(p) == before, "Cache repair rewrote the original durable compaction"
        assert await p.store.begin(compaction_key=failed_key, session_id=h.session_id,
            last_event_id=last, compression_version="v1", owner_id="retry")
        assert not await p.store.fail(failed_key, "late_original", owner_id="original")
        assert await p.store.renew(failed_key, owner_id="retry")
        assert await p.store.complete(failed_key, ["retry-memory"], owner_id="retry")
        assert (await p.store.get(failed_key)).status == "completed"
        assert await p.store.get(completed_key) == completed
        assert not await p.store.begin(compaction_key=completed_key, session_id=h.session_id,
            last_event_id=last, compression_version="v1", owner_id="runtime")
        assert await p.store.complete(running_key, ["active-memory"], owner_id="original")
        new_key = "runtime-" + uuid4().hex
        assert await p.store.begin(compaction_key=new_key, session_id=h.session_id,
            last_event_id=last, compression_version="v1", owner_id="runtime")
        assert await p.store.complete(new_key, ["runtime-memory"], owner_id="runtime")
        after = physical_compaction(p)
        await p.store.initialize()
        assert physical_compaction(p) == after
    finally:
        keys = [key async for key in hot._client.scan_iter(match=prefix + "*")]
        if keys:
            await hot._client.delete(*keys)
        await hot.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "watermark", "key", "deferred"])
async def test_compaction_schema_missing_contract_is_not_repaired(compaction_login, damage):
    p = compaction_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage == "watermark":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN last_compacted_event_sequence").format(sql.Identifier(p.table)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (p.table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE (compaction_key) DEFERRABLE").format(sql.Identifier(p.table)))
    before = physical_compaction(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_compaction(p) == before


def test_compaction_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["compaction_records"])
    assert config.postgres_preinitialized_components == ["compaction_records"]
