"""Real PG identity/transition boundaries; descriptors here are controlled inputs."""
from datetime import datetime,timezone
import json
from uuid import uuid4

import psutil
from psycopg import sql
import pytest

from test_browser_cleanup_query import browser_query,browser_inventory
from test_browser_close_receipt import close_manager
from src.core.request_context import bind_request_context
from src.schemas.browser_process_scope import BrowserAllocationProcessScope
from src.infrastructure.postgres_runtime import postgres_connect


@pytest.mark.parametrize("change",["version","active","negative_count","owner","foreign_closure","missing_closure","naive_time"])
def test_scope_facts_reject_invalid_identity_or_unconfirmed_exit(change):
    scope_id=uuid4().hex
    value={"schema_version":1,"allocation_sha256":"a"*64,"state":"closed",
        "scope":{"scope_id":scope_id,"owner":{"pid":1234,"created_at":1.0}},
        "closure":{"scope_id":scope_id,"closed_at":"2026-11-13T00:00:00Z","active_processes":0,
            "waited_processes":0,"spawned_roots":0}}
    if change=="version": value["schema_version"]=True
    elif change=="active": value["closure"]["active_processes"]=1
    elif change=="negative_count": value["closure"]["waited_processes"]=-1
    elif change=="owner": value["scope"]["owner"]["created_at"]=float("nan")
    elif change=="foreign_closure": value["closure"]["scope_id"]=uuid4().hex
    elif change=="missing_closure": value["closure"]=None
    else: value["closure"]["closed_at"]="2026-11-13T00:00:00"
    with pytest.raises(ValueError): BrowserAllocationProcessScope.model_validate_json(json.dumps(value))


async def prepared(h):
    manager=close_manager(h)
    with bind_request_context(session_id=h.lease.session_id):
        allocation=await manager.acquire("scope-store-"+uuid4().hex[:12])
    row=(await h.allocations.get_many([allocation.allocation_id],namespace=h.prefix))[allocation.allocation_id]
    descriptor={"scope_id":uuid4().hex,"method":"windows_job_at_creation",
        "owner":{"pid":psutil.Process().pid,"created_at":psutil.Process().create_time()}}
    closure={"scope_id":descriptor["scope_id"],"closed_at":datetime.now(timezone.utc).isoformat(),
        "method":"windows_job_wait_handles_and_accounting_zero","active_processes":0,
        "spawned_roots":0,"waited_processes":0}
    return row,descriptor,closure


async def current(h,row):
    return (await h.allocations.get_many([row["allocation_id"]],namespace=h.prefix))[row["allocation_id"]]


@pytest.mark.asyncio
async def test_scope_binding_is_immutable_and_closure_idempotent(browser_inventory):
    h=browser_inventory
    row,scope,closure=await prepared(h)
    first=await h.allocations.register_process_scope(row,scope)
    assert first["state"]=="open"
    assert await h.allocations.register_process_scope(row,scope)==first
    closed=await h.allocations.close_process_scope(row,scope,closure)
    before=await current(h,row)
    assert closed["state"]=="closed" and closed["scope_kind"]=="browser_native_creation_lifecycle_only"
    assert await h.allocations.close_process_scope(row,scope,closure)==closed
    assert await current(h,row)==before
    with pytest.raises(ValueError,match="reopen"):
        await h.allocations.register_process_scope(row,scope)
    with pytest.raises(ValueError,match="bound"):
        await h.allocations.bind(row["allocation_id"],[{"pid":1234,"created_at":1.0}])
    assert await current(h,row)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["scope","owner","allocation","closure","missing","already_bound"])
async def test_scope_rejects_foreign_or_unregistered_authority(browser_inventory,change):
    h=browser_inventory
    row,scope,closure=await prepared(h)
    if change not in {"missing","already_bound"}:
        await h.allocations.register_process_scope(row,scope)
    if change=="scope": scope={**scope,"scope_id":uuid4().hex}
    elif change=="owner": scope={**scope,"owner":{**scope["owner"],"pid":scope["owner"]["pid"]+1}}
    elif change=="allocation": row={**row,"generation":row["generation"]+1}
    elif change=="closure": closure={**closure,"scope_id":uuid4().hex}
    elif change=="already_bound": await h.allocations.bind(row["allocation_id"],[{"pid":1234,"created_at":1.0}])
    before=await current(h,row)
    with pytest.raises(ValueError):
        if change=="already_bound": await h.allocations.register_process_scope(row,scope)
        else: await h.allocations.close_process_scope(row,scope,closure)
    assert await current(h,row)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("phase",["open","closed"])
@pytest.mark.parametrize("change",["generation","scope"])
async def test_sql_postimage_cannot_rebind_native_scope(browser_inventory,phase,change):
    h=browser_inventory
    row,scope,closure=await prepared(h)
    if phase=="closed": await h.allocations.register_process_scope(row,scope)
    before=await current(h,row)
    function="browser_query_fn_"+uuid4().hex[:12]
    mutation=(sql.SQL("NEW.generation=NEW.generation+1;") if change=="generation" else
        sql.SQL("NEW.process_scope=jsonb_set(NEW.process_scope,'{{scope,scope_id}}',{}::jsonb);").format(
            sql.Literal(json.dumps(uuid4().hex))))
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN {} RETURN NEW; END $$").format(
                sql.Identifier(function),mutation))
            cur.execute(sql.SQL("CREATE TRIGGER drift_scope BEFORE UPDATE ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                h.allocations._table,sql.Identifier(function)))
        with pytest.raises(RuntimeError,match="postimage"):
            if phase=="open": await h.allocations.register_process_scope(row,scope)
            else: await h.allocations.close_process_scope(row,scope,closure)
        assert await current(h,row)==before
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS drift_scope ON {}").format(h.allocations._table))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))
