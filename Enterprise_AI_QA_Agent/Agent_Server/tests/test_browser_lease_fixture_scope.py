"""Live browser fixtures must never resolve another fixture's durable objects."""
from src.core.config import get_settings
from test_live_browser_leases import configured_settings
import os
import pytest

FIELDS=("postgres_resource_cleanup_table","postgres_browser_allocation_table",
    "postgres_session_resource_table","postgres_recording_table","postgres_recording_event_table")


def test_parent_and_spawned_fixture_reconstruct_one_isolated_scope():
    prefix="qa:test:browser:"+"a"*32
    parent=configured_settings(prefix)
    spawned=configured_settings(prefix)
    baseline=get_settings()
    for field in FIELDS:
        parent_name,spawned_name,baseline_name=(getattr(config.database,field) for config in (parent,spawned,baseline))
        assert parent_name==spawned_name
        assert parent_name!=baseline_name,field
        assert len(parent_name)<=63
    assert parent.orchestration.browser_cleanup_task_stream.startswith(prefix+":")
    assert parent.orchestration.browser_cleanup_task_stream==spawned.orchestration.browser_cleanup_task_stream


def test_unrelated_fixture_tables_and_host_streams_do_not_overlap():
    first=configured_settings("qa:test:browser:"+"a"*32)
    second=configured_settings("qa:test:browser:"+"b"*32)
    assert {getattr(first.database,field) for field in FIELDS}.isdisjoint(
        getattr(second.database,field) for field in FIELDS)
    assert first.orchestration.resource_browser_host_id!=second.orchestration.resource_browser_host_id
    assert first.orchestration.browser_cleanup_task_stream!=second.orchestration.browser_cleanup_task_stream


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS")!="1",reason="requires real PostgreSQL")
async def test_existing_fixture_name_is_refused_and_preserved(tmp_path):
    from uuid import uuid4
    from psycopg import sql
    from src.infrastructure.postgres_runtime import postgres_connect
    from test_live_browser_leases import Harness
    prefix="qa:test:browser:"+uuid4().hex
    settings=configured_settings(prefix)
    h=Harness(settings,prefix,tmp_path)
    name=settings.database.postgres_session_resource_table
    with postgres_connect(settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE TABLE {} (marker TEXT)").format(sql.Identifier(name)))
        cur.execute(sql.SQL("INSERT INTO {} VALUES ('retained-original')").format(sql.Identifier(name)))
    try:
        with pytest.raises(RuntimeError,match="already exists"):
            await h.initialize()
        await h.close()
        with postgres_connect(settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT marker FROM {}").format(sql.Identifier(name)))
            assert [row["marker"] for row in cur.fetchall()]==["retained-original"]
    finally:
        with postgres_connect(settings) as conn,conn.cursor() as cur:
            for table in (h.receipts._queries,h.receipts._table,h.allocations._table,
                *(sql.Identifier(getattr(settings.database,field)) for field in FIELDS[2:])):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))
        await h.queue.close()
        if h.manager._client is not None:
            keys=[key async for key in h.manager._client.scan_iter(match=prefix+":*")]
            if keys: await h.manager._client.delete(*keys)
        await h.manager.close()
