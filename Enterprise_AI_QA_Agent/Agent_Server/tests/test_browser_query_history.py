"""In-flight observations remain historical facts after their owner settles."""
import asyncio
import json
import multiprocessing
import queue as process_queue
import threading

import pytest
from psycopg import sql

from test_browser_cleanup_query import browser_query,browser_inventory,originals,process_delivery
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup import cleanup_query_request_adapter
from src.core.config import Settings
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.runtime.redis_task_worker import RedisTaskWorker
from test_browser_close_receipt import projection_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("target",["allocation","instance"])
@pytest.mark.parametrize("phase",["requested","recorded"])
@pytest.mark.parametrize("outcome",["completed","failed"])
async def test_inflight_query_remains_readable_when_real_owner_settles(browser_inventory,target,phase,outcome,request):
    h=browser_inventory
    task=process_delivery(h) if target=="instance" else h.task
    lease=ExpiredResourceLease.from_payload(task.payload)
    task_id=task.payload["task_id"]
    entered,resume=asyncio.Event(),asyncio.Event()
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    async def cleanup(value):
        entered.set()
        await resume.wait()
        await callback(value)
        if outcome=="failed": raise ConnectionError("controlled owner failure after cleanup")
    owner=asyncio.create_task(ResourceCleanupTaskHandler(h.store,{"browser":cleanup},manager=h.manager)(task))
    try:
        await asyncio.wait_for(entered.wait(),10)
        args=dict(namespace=h.prefix,observer_worker_id="concurrent-observer")
        query_id=await h.store.begin_target_query(task_id,lease,**args)
        observation=await callback.query_target(lease)
        assert observation.status=="present" and observation.cleanup_completion_observation is None
        if phase=="recorded": await h.store.finish_target_query(task_id,lease,query_id,observation,**args)
        before=await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
        assert len(before)==1
        request.node.user_properties.append(("original_request_version",before[0]["request"]["schema_version"]))
        resume.set()
        if outcome=="failed":
            with pytest.raises(ConnectionError): await owner
        else:
            await owner
        assert h.process.poll() is not None
        settled=originals(h)
        receipt=next(row["record"] for row in settled["receipt"] if row["record"]["task_id"]==task_id)
        assert receipt["status"]==outcome and receipt["attempts"]==1
        if phase=="requested":
            await h.store.finish_target_query(task_id,lease,query_id,observation,**args)
        after=await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
        assert len(after)==1 and after[0]["request"]==before[0]["request"]
        assert after[0]["requested_at"]==before[0]["requested_at"] and after[0]["result"]["status"]=="present"
        if phase=="recorded": assert after==before
        assert originals(h)==settled
        report=await h.store.reconcile(task_id,lease,namespace=h.prefix)
        assert report.status==("completed" if outcome=="completed" else "unknown")
        assert bool(await h.manager.usage_snapshot())==(outcome=="failed" or target=="instance")
    finally:
        resume.set()
        await asyncio.gather(owner,return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("field",["worker_id","attempts"])
@pytest.mark.parametrize("consumer",["history","claim","readonly"])
async def test_result_commit_cannot_reassign_original_cleanup_authority(browser_inventory,field,consumer):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original-cleanup",namespace=h.prefix)
    args=dict(namespace=h.prefix,observer_worker_id="observer")
    query_id=await h.store.begin_target_query(task_id,h.lease,**args)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    await h.store.finish_target_query(task_id,h.lease,query_id,await callback.query_target(h.lease),**args)
    await callback(h.lease)
    await h.store.finish(task_id,worker_id="original-cleanup",status="completed",lease=h.lease)
    receipt=originals(h)["receipt"][0]["record"]
    receipt[field]="forged-cleanup-worker" if field=="worker_id" else receipt[field]+1
    proof=receipt["record"]["result_commit"]
    proof[field]=receipt[field]
    plain={**receipt,"record":{k:v for k,v in receipt["record"].items() if k!="result_commit"}}
    proof["result_receipt_sha256"]=approval_value_hash(plain)
    proof["receipt_sha256"]=approval_value_hash({k:v for k,v in proof.items() if k!="receipt_sha256"})
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET worker_id=%s,attempts=%s,record=%s::jsonb WHERE task_id=%s").format(h.store._table),
            (receipt["worker_id"],receipt["attempts"],json.dumps(receipt["record"]),task_id))
    before=originals(h)
    if consumer=="readonly":
        report=await h.store.reconcile(task_id,h.lease,namespace=h.prefix)
        assert report.status=="drifted" and report.terminal_status is None
    else:
        with pytest.raises(ValueError,match="receipt|identity|original"):
            if consumer=="history": await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
            else: await h.store.begin("new-delivery",h.lease,worker_id="replacement",namespace=h.prefix)
    assert originals(h)==before and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("target",["allocation","instance"])
@pytest.mark.parametrize("mode",["legacy_running","legacy_unproved","legacy_failed","new_downgrade"])
async def test_legacy_query_shape_is_preserved_without_fabricating_missing_history(browser_inventory,target,mode):
    h=browser_inventory
    task=process_delivery(h) if target=="instance" else h.task
    lease=ExpiredResourceLease.from_payload(task.payload)
    task_id=task.payload["task_id"]
    await h.store.begin(task_id,lease,worker_id="original",namespace=h.prefix)
    if mode!="new_downgrade":
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET record=record-'receipt_schema_version' WHERE task_id=%s").format(h.store._table),(task_id,))
            if mode=="legacy_failed":
                cur.execute(sql.SQL("UPDATE {} SET status='failed',error_type='LegacyError' WHERE task_id=%s").format(h.store._table),(task_id,))
    args=dict(namespace=h.prefix,observer_worker_id="observer")
    query_id=await h.store.begin_target_query(task_id,lease,**args)
    row=(await h.store.list_target_queries(task_id,lease,namespace=h.prefix))[0]
    legacy={k:v for k,v in row["request"].items() if k!="original_receipt"}
    legacy["schema_version"]=4 if target=="instance" else 3
    assert cleanup_query_request_adapter.validate_json(json.dumps(legacy)).model_dump(mode="json")==legacy
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET request=%s::jsonb WHERE query_id=%s").format(h.store._queries),(json.dumps(legacy),query_id))
    before=originals(h)
    if mode=="new_downgrade":
        with pytest.raises(ValueError,match="downgrade"):
            await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
        assert originals(h)==before
        return
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(lease)
    await h.store.finish_target_query(task_id,lease,query_id,result,**args)
    history=await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
    assert len(history)==1 and history[0]["request"]==legacy and "original_receipt" not in history[0]["request"]
    if mode=="legacy_running":
        await h.store.finish(task_id,worker_id="original",status="completed",lease=lease)
        settled=originals(h)
        assert await h.store.list_target_queries(task_id,lease,namespace=h.prefix)==history
        assert originals(h)==settled
    elif mode=="legacy_unproved":
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET status='completed',completed_at=clock_timestamp(),updated_at=clock_timestamp() WHERE task_id=%s").format(
                h.store._table),(task_id,))
        settled=originals(h)
        with pytest.raises(ValueError,match="identity"):
            await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
        assert originals(h)==settled
    else:
        assert originals(h)==before
        assert (await h.store.begin("legacy-repeat",lease,worker_id="replacement",namespace=h.prefix)).status=="in_progress"
        assert originals(h)==before


def result_commit_worker(settings_data,prefix,window,claimed,resume,entered,trace):
    async def run():
        settings=Settings.model_validate(settings_data)
        store=PostgresResourceCleanupStore(settings)
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
        queue=RedisTaskQueue(settings.database.redis_url,stream=prefix+":cleanup",group="query",retention_seconds=0)
        adapter=BrowserResourceCleanup(settings,namespace=prefix)
        commit=store._commit_result
        def pause_commit(*args,**kwargs):
            if window=="after_proof": commit(*args,**kwargs)
            trace.put("sql_transaction_"+window)
            entered.set()
            if not threading.Event().wait(30):
                raise TimeoutError("controlled result transaction window expired")
        store._commit_result=pause_commit
        async def cleanup(lease):
            trace.put("original_claimed")
            claimed.set()
            assert await asyncio.to_thread(resume.wait,25)
            await adapter(lease)
        await manager.connect()
        await queue.connect()
        try:
            worker=RedisTaskWorker(queue,consumer="independent-result-source",reclaim_idle_ms=100,block_ms=5,
                handler=ResourceCleanupTaskHandler(store,{"browser":cleanup},manager=manager))
            await worker.run_once()
        finally:
            await queue.close()
            await manager.close()
    trace.put("result_worker_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["before_proof","after_proof"])
async def test_independent_worker_kill_rolls_back_partial_result_and_preserves_query(browser_inventory,window,request):
    h=browser_inventory
    ctx=multiprocessing.get_context("spawn")
    claimed,resume,entered,trace=ctx.Event(),ctx.Event(),ctx.Event(),ctx.Queue()
    child=ctx.Process(target=result_commit_worker,args=(h.settings.model_dump(mode="json"),h.prefix,window,
        claimed,resume,entered,trace))
    child.start()
    try:
        assert await asyncio.to_thread(claimed.wait,25),f"source never claimed; exit={child.exitcode}"
        args=dict(namespace=h.prefix,observer_worker_id="observer")
        task_id=h.task.payload["task_id"]
        callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
        query_id=await h.store.begin_target_query(task_id,h.lease,**args)
        await h.store.finish_target_query(task_id,h.lease,query_id,await callback.query_target(h.lease),**args)
        original=originals(h)
        history=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
        resume.set()
        assert await asyncio.to_thread(entered.wait,25),f"source never reached {window}; exit={child.exitcode}"
        assert h.process.poll() is not None and originals(h)==original
        projection=projection_snapshot(h)
    finally:
        resume.set()
        if child.is_alive(): child.terminate()
        await asyncio.to_thread(child.join,10)
        events=[]
        while True:
            try: events.append(trace.get_nowait())
            except process_queue.Empty: break
        request.node.user_properties.append(("result_worker_trace",json.dumps(events)))
        trace.close()
    assert not child.is_alive() and child.exitcode!=0
    assert originals(h)==original
    assert await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)==history
    def forbidden(*args,**kwargs): raise AssertionError("partial result authorized a second external cleanup")
    callback._cleanup_sync=forbidden
    worker=RedisTaskWorker(h.queue,consumer="result-recovery",reclaim_idle_ms=1,block_ms=5,
        handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager))
    assert await worker.run_once()==0
    assert originals(h)==original and projection_snapshot(h)==projection
    after=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert len(after)==2 and after[:1]==history and after[-1]["result"]["status"]=="absent"
    assert (await h.manager.usage_snapshot())["global:all"]==1
    assert (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==1
