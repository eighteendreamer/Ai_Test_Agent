"""Host/process observations never grant Session or recording projection authority."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import multiprocessing
import queue as process_queue
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import psutil
import pytest
import pytest_asyncio
from psycopg import sql

from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup,ALLOCATION_ENV,NAMESPACE_ENV,HOST_ENV
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.resource_lease_manager import ExpiredResourceLease,RedisResourceLeaseManager
from src.runtime.task_deferred import TaskDeferred
from src.runtime.redis_task_worker import RedisTaskWorker
from src.core.config import Settings
from src.core.request_context import bind_request_context
from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup import cleanup_query_result_adapter


@pytest_asyncio.fixture
async def browser_query():
    if os.environ.get("RUN_LIVE_POSTGRES_TESTS")!="1" or os.environ.get("RUN_LIVE_REDIS_TESTS")!="1":
        pytest.skip("requires real PostgreSQL and Redis")
    settings=get_settings().model_copy(deep=True)
    suffix=uuid4().hex[:12]
    settings.database.postgres_resource_cleanup_table="browser_query_receipt_"+suffix
    settings.database.postgres_browser_allocation_table="browser_query_alloc_"+suffix
    settings.orchestration.resource_browser_host_id="browser-query-host"
    prefix="qa:test:browser-query:"+suffix
    store=PostgresResourceCleanupStore(settings)
    allocations=PostgresBrowserAllocationStore(settings)
    manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
    queue=RedisTaskQueue(settings.database.redis_url,stream=prefix+":cleanup",group="query",retention_seconds=0)
    processes=[]
    try:
        await store.initialize()
        await allocations.initialize()
        await manager.connect()
        await queue.connect()
        lease=await manager.acquire(resource_type="browser",resource_id="browser-query-scope",worker_id="source-worker",
            session_id="controlled-query-session",lease_seconds=60)
        allocation_id=uuid4().hex
        await allocations.prepare(allocation_id,lease,namespace=prefix,host_id=settings.orchestration.resource_browser_host_id,
            session_name="browser-query-scope")
        assert await manager.prepare_allocation(lease,allocation_id)
        assert await manager.bind(lease,allocation_id)
        environment={**os.environ,ALLOCATION_ENV:allocation_id,NAMESPACE_ENV:prefix,HOST_ENV:settings.orchestration.resource_browser_host_id}
        process=subprocess.Popen([sys.executable,"-c","import sys; print('ready',flush=True); sys.stdin.buffer.read()"],
            stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=environment,
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
        processes.append(process)
        line=await asyncio.to_thread(process.stdout.readline)
        assert line.rstrip(b"\r\n")==b"ready"
        created_at=psutil.Process(process.pid).create_time()
        await allocations.bind(allocation_id,[{"pid":process.pid,"created_at":created_at}])
        assert await manager.retire(lease)
        deliveries=await queue.consume(consumer="observer",count=1,block_ms=5)
        assert len(deliveries)==1
        task=deliveries[0]
        expired=ExpiredResourceLease.from_payload(task.payload)
        yield SimpleNamespace(settings=settings,store=store,allocations=allocations,manager=manager,queue=queue,
            task=task,lease=expired,prefix=prefix,allocation_id=allocation_id,process=process,created_at=created_at,
            helpers=processes,environment=environment)
    finally:
        for process in processes:
            if process.stdin and not process.stdin.closed:
                process.stdin.close()
            try:
                await asyncio.to_thread(process.wait,10)
            finally:
                for pipe in (process.stdout,process.stderr):
                    if pipe:
                        pipe.close()
        if manager._client is not None:
            keys=[key async for key in manager._client.scan_iter(match=prefix+":*")]
            if keys:
                await manager._client.delete(*keys)
        await queue.close()
        await manager.close()
        with postgres_connect(settings) as conn,conn.cursor() as cur:
            for table in (store._queries,store._table,allocations._table):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))


def originals(h):
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        result={}
        for name,table in (("receipt",h.store._table),("allocation",h.allocations._table)):
            cur.execute(sql.SQL("SELECT to_jsonb(r) AS record FROM {} r ORDER BY to_jsonb(r)::text").format(table))
            result[name]=cur.fetchall()
        return result


async def close_helper(h):
    h.process.stdin.close()
    assert await asyncio.to_thread(h.process.wait,10)==0


@pytest.mark.asyncio
@pytest.mark.parametrize("present",[True,False])
async def test_query_real_owned_process_preserves_allocation_and_does_not_signal(browser_query,present):
    h=browser_query
    if not present:
        await close_helper(h)
    before=originals(h)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    result=await callback.query_target(h.lease)
    assert result.status==("present" if present else "absent")
    assert result.reason_code==("process_present" if present else "processes_absent")
    assert result.cleanup_completion_observation is None
    assert (result.absence_observation is not None)==(not present)
    if not present:
        proof=result.absence_observation
        assert proof.scope=="browser_bound_process_set_absence_only" and proof.process_count==1
        assert proof.allocation_id==h.allocation_id and proof.host_id==h.settings.orchestration.resource_browser_host_id
    assert originals(h)==before and (h.process.poll() is None)==present
    assert (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("failed",[False,True])
async def test_original_worker_journals_browser_absence_but_keeps_projection_and_quota_unresolved(browser_query,failed):
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    if failed:
        await h.store.finish(task_id,worker_id="source-cleanup",status="failed",error_type="ConnectionError")
    before=originals(h)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    def forbidden(*args,**kwargs):
        raise AssertionError("query dispatched cleanup or projected Session/recording")
    callback._cleanup_sync=forbidden
    h.allocations.mark_session_released=forbidden
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    with pytest.raises(TaskDeferred):
        await handler(h.task)
    rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert len(rows)==1 and rows[0]["request"]["schema_version"]==3
    assert rows[0]["request"]["method"]=="psutil_allocation_pid_create_time"
    assert rows[0]["result"]["status"]=="absent" and rows[0]["result"]["absence_observation"]
    assert "lease_token" not in json.dumps(rows,default=str)
    assert originals(h)==before and (await h.manager.usage_snapshot())["global:all"]==1
    report=await h.store.reconcile(task_id,h.lease,namespace=h.prefix)
    assert report.status=="unknown" and not await h.store.completed(task_id,allocation_id=h.allocation_id,
        lease=h.lease,namespace=h.prefix)


@pytest.mark.asyncio
@pytest.mark.parametrize("field",["process_count","process_set_sha256"])
async def test_query_reader_rejects_changed_bound_process_set_evidence(browser_query,field):
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    args={"namespace":h.prefix,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(task_id,h.lease,**args)
    await h.store.finish_target_query(task_id,h.lease,query_id,await callback.query_target(h.lease),**args)
    rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    data=rows[0]["result"]
    data["absence_observation"][field]=2 if field=="process_count" else "0"*64
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET result=%s::jsonb WHERE query_id=%s").format(h.store._queries),(json.dumps(data),query_id))
    before=originals(h)
    with pytest.raises(ValueError,match="process"):
        await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert originals(h)==before and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("processes",[[{"pid":True,"created_at":1.0}],[{"pid":1,"created_at":"not-a-time"}],[{"pid":1}]])
async def test_malformed_bound_process_identity_is_rejected_before_os_query(browser_query,processes,monkeypatch):
    h=browser_query
    await close_helper(h)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes=%s::jsonb").format(h.allocations._table),(json.dumps(processes),))
    def forbidden(*args):
        raise AssertionError("malformed PID identity reached psutil")
    monkeypatch.setattr("src.runtime.browser_resource_cleanup.psutil.Process",forbidden)
    before=originals(h)
    with pytest.raises(ValueError):
        await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    assert originals(h)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("target",["result","absence"])
async def test_browser_query_boolean_version_is_not_an_explicit_proof_version(browser_query,target):
    h=browser_query
    await close_helper(h)
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    data=result.model_dump(mode="json")
    if target=="result":
        data["schema_version"]=True
    else:
        data["absence_observation"]["schema_version"]=True
    with pytest.raises(ValueError,match="version"):
        cleanup_query_result_adapter.validate_json(json.dumps(data))


@pytest.mark.asyncio
async def test_bound_set_absence_does_not_prove_a_later_unbound_process_is_gone(browser_query,monkeypatch):
    h=browser_query
    await close_helper(h)
    later=subprocess.Popen([sys.executable,"-c","import sys; print('ready',flush=True); sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.PIPE,env=h.environment,
        creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0))
    h.helpers.append(later)
    assert (await asyncio.to_thread(later.stdout.readline)).rstrip(b"\r\n")==b"ready"
    def unrelated_inventory():
        raise AssertionError("bounded observation enumerated unrelated processes")
    monkeypatch.setattr("src.runtime.browser_resource_cleanup.psutil.process_iter",unrelated_inventory)
    before=originals(h)
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    assert result.status=="absent" and result.absence_observation.scope=="browser_bound_process_set_absence_only"
    assert result.absence_observation.process_set_sha256==approval_value_hash([{"pid":h.process.pid,"created_at":h.created_at}])
    assert result.cleanup_completion_observation is None and later.poll() is None and originals(h)==before


@pytest.mark.asyncio
async def test_unconfirmed_launch_never_means_process_absence(browser_query):
    h=browser_query
    await close_helper(h)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes='[]'::jsonb").format(h.allocations._table))
    before=originals(h)
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    assert result.status=="unknown" and result.reason_code=="launch_unconfirmed" and result.absence_observation is None
    assert originals(h)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["host","lease","namespace"])
async def test_foreign_browser_identity_is_not_queried(browser_query,change,monkeypatch):
    h=browser_query
    settings=h.settings.model_copy(deep=True)
    namespace=h.prefix
    lease=h.lease
    if change=="host": settings.orchestration.resource_browser_host_id="other-host"
    if change=="lease": lease=replace(lease,fencing_token=lease.fencing_token+1)
    if change=="namespace": namespace="other-namespace"
    def forbidden(*args):
        raise AssertionError("foreign allocation reached OS query")
    monkeypatch.setattr("src.runtime.browser_resource_cleanup.psutil.Process",forbidden)
    before=originals(h)
    result=await BrowserResourceCleanup(settings,allocations=h.allocations,namespace=namespace).query_target(lease)
    assert result.status=="unknown" and result.reason_code==("host_mismatch" if change=="host" else "allocation_identity_mismatch")
    assert originals(h)==before and h.process.poll() is None


@pytest.mark.asyncio
async def test_bound_pid_access_denied_is_visible_without_exception_body(browser_query,monkeypatch,caplog):
    h=browser_query
    def denied(pid):
        assert pid==h.process.pid
        raise psutil.AccessDenied(pid,msg="private process query diagnostic")
    monkeypatch.setattr("src.runtime.browser_resource_cleanup.psutil.Process",denied)
    caplog.set_level("INFO")
    before=originals(h)
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    assert result.status=="unknown" and result.error_type=="AccessDenied" and result.absence_observation is None
    assert "private process query diagnostic" not in result.model_dump_json()+caplog.text
    assert originals(h)==before and h.process.poll() is None


@pytest.mark.asyncio
async def test_reused_pid_is_never_read_or_signalled_as_the_original(browser_query,monkeypatch):
    h=browser_query
    await close_helper(h)
    # Simulated PID reuse using this real live test process's different creation
    # time; no OS PID recycling is claimed by this fixture.
    current=psutil.Process()
    stale={"pid":current.pid,"created_at":current.create_time()-100}
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes=%s::jsonb").format(h.allocations._table),(json.dumps([stale]),))
    def forbidden(self):
        raise AssertionError("reused PID environment was read")
    monkeypatch.setattr(psutil.Process,"environ",forbidden)
    result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
    assert result.status=="absent" and result.absence_observation.process_set_sha256==approval_value_hash([stale])
    assert result.cleanup_completion_observation is None


@pytest.mark.asyncio
async def test_query_context_and_source_drift_are_checked_without_projection(browser_query,monkeypatch):
    h=browser_query
    await close_helper(h)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    with bind_request_context(worker_id="explicit-query-worker"):
        result=await callback.query_target(h.lease)
    assert result.absence_observation.observer_worker_id=="explicit-query-worker"
    query=callback._query_sync
    def changed(allocation):
        reason=query(allocation)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET generation=generation+1").format(h.allocations._table))
        return reason
    monkeypatch.setattr(callback,"_query_sync",changed)
    result=await callback.query_target(h.lease)
    assert result.status=="unknown" and result.reason_code=="allocation_identity_mismatch"
    assert result.absence_observation is None and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("phase",["request","result"])
@pytest.mark.parametrize("change",["allocation","query"])
async def test_query_transaction_trigger_drift_rolls_back_its_originals(browser_query,phase,change):
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    args={"namespace":h.prefix,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(task_id,h.lease,**args) if phase=="result" else None
    before=originals(h)
    queries_before=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    function="browser_query_fn_"+uuid4().hex[:12]
    mutation=(sql.SQL("UPDATE {} SET generation=generation+1 WHERE allocation_id=NEW.request->'lease'->>'allocation_id';").format(
        h.allocations._table) if change=="allocation" else
        sql.SQL("UPDATE {} SET request=jsonb_set(request,'{{observer_worker_id}}','\"forged-observer\"') WHERE query_id=NEW.query_id;").format(h.store._queries))
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            condition="TRUE" if phase=="request" else "NEW.result IS NOT NULL AND OLD.result IS NULL"
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN IF {} THEN {} END IF; RETURN NEW; END $$").format(
                sql.Identifier(function),sql.SQL(condition),mutation))
            cur.execute(sql.SQL("CREATE TRIGGER drift_query AFTER {} ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                sql.SQL("INSERT" if phase=="request" else "UPDATE"),h.store._queries,sql.Identifier(function)))
        with pytest.raises(ValueError):
            if phase=="request":
                await h.store.begin_target_query(task_id,h.lease,**args)
            else:
                result=await BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix).query_target(h.lease)
                await h.store.finish_target_query(task_id,h.lease,query_id,result,**args)
        assert originals(h)==before
        assert await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)==queries_before
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS drift_query ON {}").format(h.store._queries))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["allocation","processes","original","version","host","kind"])
async def test_recorded_browser_query_conflicts_do_not_become_cleanup_authority(browser_query,change):
    from src.schemas.resource_cleanup import DockerResourceQueryObservation
    from datetime import datetime,timezone
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    await h.store.finish(task_id,worker_id="source-cleanup",status="failed",error_type="ConnectionError")
    args={"namespace":h.prefix,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(task_id,h.lease,**args)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    result=await callback.query_target(h.lease)
    await h.store.finish_target_query(task_id,h.lease,query_id,result,**args)
    request=(await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix))[0]["request"]
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        if change=="allocation":
            cur.execute(sql.SQL("UPDATE {} SET generation=generation+1").format(h.allocations._table))
        elif change=="processes":
            cur.execute(sql.SQL("UPDATE {} SET processes='[]'::jsonb").format(h.allocations._table))
        elif change=="original":
            cur.execute(sql.SQL("UPDATE {} SET error_type='changed'").format(h.store._table))
        elif change=="kind":
            wrong=DockerResourceQueryObservation(status="unknown",reason_code="query_unconfirmed",observed_at=datetime.now(timezone.utc))
            cur.execute(sql.SQL("UPDATE {} SET result=%s::jsonb WHERE query_id=%s").format(h.store._queries),(wrong.model_dump_json(),query_id))
        else:
            request["schema_version"]="3" if change=="version" else 3
            if change=="host": request["host_id"]="other-host"
            cur.execute(sql.SQL("UPDATE {} SET request=%s::jsonb WHERE query_id=%s").format(h.store._queries),(json.dumps(request),query_id))
    before=originals(h)
    with pytest.raises(ValueError):
        await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    with pytest.raises(ValueError):
        await h.store.begin(task_id,h.lease,worker_id="observer",namespace=h.prefix)
    with pytest.raises(ValueError):
        await h.store.complete_observed_absence(task_id,h.lease,result.absence_observation,namespace=h.prefix)
    assert originals(h)==before and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary",["request_ack","result_ack","cancel_query"])
async def test_browser_query_ack_loss_or_cancellation_preserves_history_and_originals(browser_query,boundary):
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    await h.store.finish(task_id,worker_id="source-cleanup",status="failed",error_type="ConnectionError")
    original=originals(h)
    begin,finish=h.store.begin_target_query,h.store.finish_target_query
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    entered=asyncio.Event()
    query=callback.query_target
    async def cancelled_query(*args):
        entered.set()
        await asyncio.Event().wait()
    async def request_ack(*args,**kwargs):
        await begin(*args,**kwargs)
        raise ConnectionError("private browser request ACK body")
    async def result_ack(*args,**kwargs):
        await finish(*args,**kwargs)
        raise ConnectionError("private browser result ACK body")
    if boundary=="request_ack": h.store.begin_target_query=request_ack
    if boundary=="result_ack": h.store.finish_target_query=result_ack
    if boundary=="cancel_query": callback.query_target=cancelled_query
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    if boundary=="cancel_query":
        pending=asyncio.create_task(handler(h.task))
        try:
            await asyncio.wait_for(entered.wait(),10)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            if not pending.done(): pending.cancel()
            await asyncio.gather(pending,return_exceptions=True)
    else:
        with pytest.raises(ConnectionError):
            await handler(h.task)
    rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert len(rows)==1 and (rows[0]["result"] is not None)==(boundary=="result_ack")
    h.store.begin_target_query,h.store.finish_target_query,callback.query_target=begin,finish,query
    with pytest.raises(TaskDeferred):
        await handler(h.task)
    after=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert after[:1]==rows and len(after)==2 and after[-1]["result"]["status"]=="absent"
    assert originals(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


def browser_query_worker(settings_data,prefix,window,entered,trace):
    async def run():
        settings=Settings.model_validate(settings_data)
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
        queue=RedisTaskQueue(settings.database.redis_url,stream=prefix+":cleanup",group="query",retention_seconds=0)
        store=PostgresResourceCleanupStore(settings)
        callback=BrowserResourceCleanup(settings,namespace=prefix)
        begin,finish,query=store.begin_target_query,store.finish_target_query,callback.query_target
        async def pause(event):
            trace.put(event)
            entered.set()
            await asyncio.Event().wait()
        async def requested(*args,**kwargs):
            value=await begin(*args,**kwargs)
            if window=="request": await pause("request_committed")
            return value
        async def observed(*args):
            value=await query(*args)
            assert value.status=="absent" and value.cleanup_completion_observation is None
            trace.put("bound_originals_observed")
            if window=="observation": await pause("observation_returned")
            return value
        async def recorded(*args,**kwargs):
            await finish(*args,**kwargs)
            if window=="result": await pause("result_committed")
        def forbidden(*args):
            raise AssertionError("query worker entered process cleanup")
        callback._cleanup_sync=forbidden
        store.begin_target_query,store.finish_target_query,callback.query_target=requested,recorded,observed
        await manager.connect()
        await queue.connect()
        try:
            worker=RedisTaskWorker(queue,consumer="independent-query",reclaim_idle_ms=1,block_ms=5,
                handler=ResourceCleanupTaskHandler(store,{"browser":callback},manager=manager))
            await worker.run_once()
            raise AssertionError("query process missed its interruption window")
        finally:
            await queue.close()
            await manager.close()
    trace.put("worker_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["request","observation","result"])
async def test_independent_browser_query_worker_kill_never_completes_cleanup(browser_query,window,request):
    h=browser_query
    await close_helper(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup")
    await h.store.finish(task_id,worker_id="source-cleanup",status="failed",error_type="ConnectionError")
    before=originals(h)
    ctx=multiprocessing.get_context("spawn")
    entered,trace=ctx.Event(),ctx.Queue()
    process=ctx.Process(target=browser_query_worker,args=(h.settings.model_dump(mode="json"),h.prefix,window,entered,trace))
    process.start()
    try:
        reached=await asyncio.to_thread(entered.wait,25)
        events=[]
        while True:
            try: events.append(trace.get_nowait())
            except process_queue.Empty: break
        request.node.user_properties.append(("query_worker_trace",json.dumps(events)))
        assert reached,f"query missed {window}; exit={process.exitcode}; trace={events}"
        rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
        assert len(rows)==1 and (rows[0]["result"] is not None)==(window=="result")
        assert originals(h)==before
    finally:
        if process.is_alive(): process.terminate()
        await asyncio.to_thread(process.join,10)
        trace.close()
    assert not process.is_alive() and process.exitcode!=0
    handler=ResourceCleanupTaskHandler(h.store,{"browser":BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)},manager=h.manager)
    worker=RedisTaskWorker(h.queue,consumer="replacement-query",reclaim_idle_ms=1,block_ms=5,handler=handler)
    assert await worker.run_once()==0
    after=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert len(after)==2 and after[:1]==rows and after[-1]["result"]["status"]=="absent"
    assert originals(h)==before and (await h.manager.usage_snapshot())["global:all"]==1
    assert (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==1
