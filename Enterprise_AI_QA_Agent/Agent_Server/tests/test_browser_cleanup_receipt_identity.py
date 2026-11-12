"""The accepted process intent must survive SQL writes before granting authority."""
import json
from uuid import uuid4

import pytest
from psycopg import sql

from test_browser_cleanup_query import (
    browser_query,browser_inventory,process_delivery,start_later_helper,originals,
)
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler


@pytest.mark.asyncio
@pytest.mark.parametrize("phase",["claim","finish"])
@pytest.mark.parametrize("change",["target","worker","attempt"])
async def test_process_receipt_sql_postimage_cannot_change_authority(browser_inventory,phase,change,request):
    h=browser_inventory
    later=await start_later_helper(h)
    task=process_delivery(h)
    other=process_delivery(h,process=later)
    function="browser_query_fn_"+uuid4().hex[:12]
    if change=="target":
        mutation=sql.SQL("NEW.record=NEW.record || {}::jsonb;").format(sql.Literal(json.dumps({
            key:other.payload[key] for key in ("browser_process_pid","browser_process_created_at")})))
    elif change=="worker":
        mutation=sql.SQL("NEW.worker_id='forged-worker';")
    else:
        mutation=sql.SQL("NEW.attempts=NEW.attempts+1;")
    condition="TRUE" if phase=="claim" else "OLD.status='running' AND NEW.status='completed'"
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    sessions=[r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]
    before=originals(h)
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN IF {} THEN {} END IF; RETURN NEW; END $$").format(
                sql.Identifier(function),sql.SQL(condition),mutation))
            cur.execute(sql.SQL("CREATE TRIGGER drift_receipt BEFORE {} ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                sql.SQL("INSERT" if phase=="claim" else "UPDATE"),h.store._table,sql.Identifier(function)))
        with pytest.raises(ValueError,match="receipt|identity"):
            await handler(task)
        after=originals(h)
        assert (h.process.poll() is None)==(phase=="claim") and later.poll() is None
        assert after["allocation"]==before["allocation"]
        if phase=="claim":
            assert after==before
        else:
            assert len(after["receipt"])==1
            receipt=after["receipt"][0]["record"]
            assert receipt["status"]=="running" and receipt["worker_id"]=="cleanup" and receipt["attempts"]==1
            assert receipt["record"]["browser_process_pid"]==h.process.pid
        assert [r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]==sessions
        assert (await h.manager.usage_snapshot())["global:all"]==1
    finally:
        request.node.user_properties.append(("postimage_signal_evidence",json.dumps({
            "original_process_alive":h.process.poll() is None,"other_process_alive":later.poll() is None,
            "receipt_rows":len(originals(h)["receipt"])})))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS drift_receipt ON {}").format(h.store._table))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))


@pytest.mark.asyncio
async def test_process_result_rejects_identity_changed_before_finish_transaction(browser_inventory):
    h=browser_inventory
    later=await start_later_helper(h)
    task=process_delivery(h)
    other=process_delivery(h,process=later)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    async def drift_after_signal(lease):
        await callback(lease)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET record=record || %s::jsonb").format(h.store._table),
                (json.dumps({key:other.payload[key] for key in ("browser_process_pid","browser_process_created_at")}),))
    with pytest.raises(ValueError,match="identity"):
        await ResourceCleanupTaskHandler(h.store,{"browser":drift_after_signal},manager=h.manager)(task)
    rows=originals(h)["receipt"]
    assert len(rows)==1 and rows[0]["record"]["status"]=="running"
    assert h.process.poll() is not None and later.poll() is None
    assert (await h.manager.usage_snapshot())["global:all"]==1
