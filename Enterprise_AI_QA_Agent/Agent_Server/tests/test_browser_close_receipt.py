"""Local Browser close and Stream recovery consume the same original receipt."""
import asyncio
import json
import multiprocessing
import queue as process_queue
from uuid import uuid4

import pytest
from psycopg import sql
import psutil

from test_browser_cleanup_query import browser_query,browser_inventory,originals,start_later_helper
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.browser_resource_manager import BrowserResourceManager
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.resource_lease_manager import ResourceUnavailable
from src.runtime.redis_task_worker import RedisTaskWorker
from src.application.context.mcp_runtime_service import MCPRuntimeService
from types import SimpleNamespace
from unittest.mock import AsyncMock
from test_python_playwright_lifecycle import ControlledRuntime
from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_store import PostgresRecordingStore
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.schemas.session_resource import SessionResourceRecord,SessionResourceKind
from src.schemas.recording import RecordingSession,RecordingDriverKind,RecordingStatus


def close_manager(h):
    return BrowserResourceManager(h.settings,lease_manager=h.manager,allocations=h.allocations)


@pytest.mark.asyncio
@pytest.mark.parametrize("status",["running","failed"])
async def test_local_close_cannot_bypass_unknown_receipt_and_signal_again(browser_inventory,status):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original-cleanup",namespace=h.prefix)
    if status=="failed":
        await h.store.finish(task_id,worker_id="original-cleanup",status="failed",error_type="ConnectionError",lease=h.lease)
    before=originals(h)
    sessions=[r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]
    with pytest.raises(ResourceUnavailable,match="browser_cleanup_pending_on_owner_host"):
        await close_manager(h).request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert h.process.poll() is None and originals(h)==before
    assert [r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]==sessions
    assert (await h.manager.usage_snapshot())["global:all"]==1
    rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
    assert len(rows)==1 and rows[0]["result"]["status"]=="present"


@pytest.mark.asyncio
async def test_local_close_reuses_completed_receipt_without_killing_late_process(browser_inventory):
    h=browser_inventory
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    await ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)(h.task)
    before=originals(h)
    sessions=[r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]
    later=await start_later_helper(h)
    await close_manager(h).request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert later.poll() is None,"local close bypassed the completed original receipt"
    assert originals(h)==before
    assert [r.model_dump(mode="json") for r in await h.sessions.list(h.lease.session_id)]==sessions
    assert not await h.manager.usage_snapshot()


@pytest.mark.asyncio
async def test_local_close_commits_receipt_then_stream_only_finalizes_and_acks(browser_inventory):
    h=browser_inventory
    await close_manager(h).request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert h.process.poll() is not None
    report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
    assert report.status=="completed" and report.attempts==1
    assert not await h.manager.usage_snapshot()
    before=originals(h)
    def forbidden(*args,**kwargs):
        raise AssertionError("Stream recovery repeated local close")
    worker=RedisTaskWorker(h.queue,consumer="after-local-close",reclaim_idle_ms=1,block_ms=5,
        handler=ResourceCleanupTaskHandler(h.store,{"browser":forbidden},manager=h.manager))
    assert await worker.run_once()==1
    assert originals(h)==before and (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==0


def mcp_service(h,close):
    service=MCPRuntimeService.__new__(MCPRuntimeService)
    service.browser_resources=close_manager(h)
    async def request(scope,**kwargs):
        await service.browser_resources.request_close(scope,allocation_id=kwargs.get("allocation_id") or h.allocation_id,
            close_handle=lambda:close(scope,**kwargs))
    service._playwright_cli=SimpleNamespace(session_info=lambda scope:{"allocation_id":h.allocation_id},
        close_session=request)
    return service


@pytest.mark.asyncio
@pytest.mark.parametrize("status",["running","failed","completed"])
async def test_mcp_handle_close_never_precedes_original_receipt_authority(browser_inventory,status):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original-cleanup",namespace=h.prefix)
    if status!="running":
        await h.store.finish(task_id,worker_id="original-cleanup",status=status,
            error_type="ConnectionError" if status=="failed" else None,lease=h.lease)
    before=originals(h)
    calls=[]
    async def close(scope,**kwargs):
        calls.append(scope)
    service=mcp_service(h,close)
    if status=="completed":
        await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    else:
        with pytest.raises(ResourceUnavailable):
            await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    assert not calls,"MCP closed its handle before checking the original receipt"
    assert originals(h)==before and h.process.poll() is None


@pytest.mark.asyncio
async def test_mcp_first_handle_close_runs_inside_claim_and_shared_result(browser_inventory):
    h=browser_inventory
    calls=[]
    async def close(scope,**kwargs):
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
        assert report.receipt_status=="running" and report.attempts==1
        calls.append(scope)
        h.process.stdin.close()
        assert await asyncio.to_thread(h.process.wait,10)==0
    service=mcp_service(h,close)
    await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    before=originals(h)
    assert len(calls)==1 and before["receipt"][0]["record"]["status"]=="completed"
    await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    assert len(calls)==1 and originals(h)==before and not await h.manager.usage_snapshot()


@pytest.mark.asyncio
async def test_mcp_close_cannot_dispose_replacement_handle_after_claim(browser_inventory,tmp_path,monkeypatch):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.profile_dir=None
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,generation=1,lease=h.lease)
    service=mcp_service(h,None)
    runtime._resource_manager=service.browser_resources
    runtime._resource_manager.retire=AsyncMock()
    service._playwright_cli=runtime
    begin=type(h.store).begin
    async def replace_after_claim(store,*args,**kwargs):
        result=await begin(store,*args,**kwargs)
        session.allocation=SimpleNamespace(allocation_id="f"*32,generation=2,lease=h.lease)
        return result
    monkeypatch.setattr(type(h.store),"begin",replace_after_claim)
    try:
        await service.close_browser_session(scope,allocation_id=h.allocation_id)
        session.context.close.assert_not_awaited()
        session.browser.close.assert_not_awaited()
        session.playwright.stop.assert_not_awaited()
        runtime._resource_manager.retire.assert_not_awaited()
        assert runtime._sessions[scope] is session and h.process.poll() is not None
    finally:
        runtime._resource_manager=None
        await runtime.close()


def projection_snapshot(h):
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        result={}
        for name in (h.settings.database.postgres_session_resource_table,h.settings.database.postgres_recording_table):
            cur.execute(sql.SQL("SELECT to_jsonb(r) AS record FROM {} r ORDER BY to_jsonb(r)::text").format(sql.Identifier(name)))
            result[name]=cur.fetchall()
        return result


@pytest.mark.asyncio
async def test_competing_mcp_closes_share_one_handle_command_and_receipt(browser_inventory):
    h=browser_inventory
    entered,resume=asyncio.Event(),asyncio.Event()
    calls=[]
    async def close(scope,**kwargs):
        calls.append(scope)
        entered.set()
        await resume.wait()
        h.process.stdin.close()
        assert await asyncio.to_thread(h.process.wait,10)==0
    service=mcp_service(h,close)
    operation=asyncio.create_task(service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id))
    try:
        await asyncio.wait_for(entered.wait(),10)
        before=originals(h)
        with pytest.raises(ResourceUnavailable):
            await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
        assert originals(h)==before and len(calls)==1 and h.process.poll() is None
    finally:
        resume.set()
        await operation
    receipt=originals(h)["receipt"]
    assert len(receipt)==1 and receipt[0]["record"]["status"]=="completed" and receipt[0]["record"]["attempts"]==1
    assert not await h.manager.usage_snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("signal",[False,True])
async def test_mcp_handle_error_retains_original_failure_and_never_closes_again(browser_inventory,signal,caplog):
    h=browser_inventory
    calls=[]
    async def close(scope,**kwargs):
        calls.append(scope)
        if signal:
            h.process.stdin.close()
            assert await asyncio.to_thread(h.process.wait,10)==0
        raise ConnectionError("private-local-handle-diagnostic")
    service=mcp_service(h,close)
    projection=projection_snapshot(h)
    with pytest.raises(ConnectionError,match="private-local-handle-diagnostic"):
        await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    before=originals(h)
    assert before["receipt"][0]["record"]["status"]=="failed"
    with pytest.raises(ResourceUnavailable):
        await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    assert len(calls)==1 and originals(h)==before and projection_snapshot(h)==projection
    assert (h.process.poll() is None)==(not signal) and (await h.manager.usage_snapshot())["global:all"]==1
    assert "private-local-handle-diagnostic" not in caplog.text


@pytest.mark.asyncio
async def test_cancelled_mcp_handle_close_keeps_unknown_without_retry(browser_inventory):
    h=browser_inventory
    entered=asyncio.Event()
    calls=[]
    async def close(scope,**kwargs):
        calls.append(scope)
        h.process.stdin.close()
        assert await asyncio.to_thread(h.process.wait,10)==0
        entered.set()
        await asyncio.Event().wait()
    service=mcp_service(h,close)
    projection=projection_snapshot(h)
    operation=asyncio.create_task(service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id))
    try:
        await asyncio.wait_for(entered.wait(),10)
    finally:
        operation.cancel()
        with pytest.raises(asyncio.CancelledError): await operation
    before=originals(h)
    assert before["receipt"][0]["record"]["status"]=="running"
    with pytest.raises(ResourceUnavailable):
        await service.close_browser_session(h.lease.resource_id,allocation_id=h.allocation_id)
    assert len(calls)==1 and originals(h)==before and projection_snapshot(h)==projection
    assert (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary",["before_receipt","after_receipt","finalize"])
async def test_local_close_ack_loss_recovers_only_original_receipt(browser_inventory,boundary,monkeypatch):
    h=browser_inventory
    finish=PostgresResourceCleanupStore.finish
    finalize=h.manager.complete_cleanup
    async def lose_finish(store,*args,**kwargs):
        if boundary=="after_receipt": await finish(store,*args,**kwargs)
        raise ConnectionError("controlled local receipt acknowledgement loss")
    async def lose_finalize(*args,**kwargs):
        await finalize(*args,**kwargs)
        raise ConnectionError("controlled local quota acknowledgement loss")
    if boundary=="finalize": monkeypatch.setattr(h.manager,"complete_cleanup",lose_finalize)
    else: monkeypatch.setattr(PostgresResourceCleanupStore,"finish",lose_finish)
    resources=close_manager(h)
    with pytest.raises(ConnectionError):
        await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert h.process.poll() is not None
    before=originals(h)
    projection=projection_snapshot(h)
    monkeypatch.setattr(PostgresResourceCleanupStore,"finish",finish)
    monkeypatch.setattr(h.manager,"complete_cleanup",finalize)
    def forbidden(*args,**kwargs):
        raise AssertionError("local acknowledgement recovery repeated cleanup")
    monkeypatch.setattr(BrowserResourceCleanup,"_cleanup_sync",forbidden)
    if boundary=="before_receipt":
        with pytest.raises(ResourceUnavailable):
            await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    else:
        await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert originals(h)==before and projection_snapshot(h)==projection
    assert bool(await h.manager.usage_snapshot())==(boundary=="before_receipt")


def local_close_worker(settings_data,prefix,scope,allocation_id,window,entered,trace):
    async def run():
        settings=Settings.model_validate(settings_data)
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
        await manager.connect()
        finish=PostgresResourceCleanupStore.finish
        callback=BrowserResourceCleanup.__call__
        async def pause_finish(store,*args,**kwargs):
            if window=="committed": await finish(store,*args,**kwargs)
            trace.put("local_close_receipt_"+window)
            entered.set()
            await asyncio.Event().wait()
        async def pause_callback(adapter,lease):
            trace.put("local_close_claimed")
            entered.set()
            await asyncio.Event().wait()
        if window=="claimed": BrowserResourceCleanup.__call__=pause_callback
        else: PostgresResourceCleanupStore.finish=pause_finish
        try:
            await BrowserResourceManager(settings,lease_manager=manager).request_close(scope,allocation_id=allocation_id)
            raise AssertionError("local close missed interruption window")
        finally:
            PostgresResourceCleanupStore.finish=finish
            BrowserResourceCleanup.__call__=callback
            await manager.close()
    trace.put("local_close_worker_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["claimed","uncommitted","committed"])
async def test_independent_local_close_kill_obeys_same_stream_recovery(browser_inventory,window,request):
    h=browser_inventory
    ctx=multiprocessing.get_context("spawn")
    entered,trace=ctx.Event(),ctx.Queue()
    process=ctx.Process(target=local_close_worker,args=(h.settings.model_dump(mode="json"),h.prefix,h.lease.resource_id,
        h.allocation_id,window,entered,trace))
    process.start()
    try:
        reached=await asyncio.to_thread(entered.wait,25)
        events=[]
        while True:
            try: events.append(trace.get_nowait())
            except process_queue.Empty: break
        request.node.user_properties.append(("local_close_worker_trace",json.dumps(events)))
        assert reached,f"local close missed {window}; exit={process.exitcode}; trace={events}"
        assert (h.process.poll() is None)==(window=="claimed")
        before=originals(h)
        projection=projection_snapshot(h)
        assert before["receipt"][0]["record"]["status"]==("completed" if window=="committed" else "running")
    finally:
        if process.is_alive(): process.terminate()
        await asyncio.to_thread(process.join,10)
        trace.close()
    assert not process.is_alive() and process.exitcode!=0
    resources=close_manager(h)
    if window=="committed":
        await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    else:
        with pytest.raises(ResourceUnavailable):
            await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    assert originals(h)==before and projection_snapshot(h)==projection
    def forbidden(*args,**kwargs):
        raise AssertionError("Stream recovery repeated local cleanup")
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    callback._cleanup_sync=forbidden
    worker=RedisTaskWorker(h.queue,consumer="recover-local-close",reclaim_idle_ms=1,block_ms=5,
        handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager))
    assert await worker.run_once()==(1 if window=="committed" else 0)
    assert originals(h)==before and projection_snapshot(h)==projection
    assert bool(await h.manager.usage_snapshot())==(window!="committed")


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal",[None,RecordingStatus.completed,RecordingStatus.failed,RecordingStatus.discarded])
async def test_local_close_uses_original_session_and_recording_projection(browser_inventory,terminal):
    h=browser_inventory
    suffix=uuid4().hex
    record_store=PostgresRecordingStore(h.settings)
    recording=RecordingSession(project_id="recording-close-project-"+suffix,entry_url="about:blank",
        session_id="recording-close-session-"+suffix,driver_kind=RecordingDriverKind.playwright_managed,
        metadata={"browser_lease_namespace":h.prefix,"browser_host_id":h.settings.orchestration.resource_browser_host_id})
    await record_store.create_session(recording)
    scope="recording-close-"+suffix
    lease=await h.manager.acquire(resource_type="browser",resource_id="browser:"+scope,worker_id="recording-owner",
        lease_seconds=60,project_id=recording.project_id,session_id=recording.session_id)
    allocation_id=uuid4().hex
    generation=await h.allocations.prepare(allocation_id,lease,namespace=h.prefix,
        host_id=h.settings.orchestration.resource_browser_host_id,session_name=scope,recording_id=recording.id)
    assert await h.manager.prepare_allocation(lease,allocation_id) and await h.manager.bind(lease,allocation_id)
    environment=h.environment
    from src.runtime.browser_resource_cleanup import ALLOCATION_ENV
    h.environment={**environment,ALLOCATION_ENV:allocation_id}
    try:
        process=await start_later_helper(h)
    finally:
        h.environment=environment
    await h.allocations.bind(allocation_id,[{"pid":process.pid,"created_at":psutil.Process(process.pid).create_time()}])
    await h.sessions.save(SessionResourceRecord(session_id=lease.session_id,kind=SessionResourceKind.browser_session,
        resource_key=scope,metadata={"allocation_id":allocation_id,"allocation_generation":generation}))
    if terminal is not None: await record_store.update_status(recording.id,terminal)
    record_before=(await record_store.get_session(recording.id)).model_dump(mode="json")
    resources=close_manager(h)
    await resources.request_close(scope,allocation_id=allocation_id)
    assert process.poll() is not None and h.process.poll() is None
    record_after=(await record_store.get_session(recording.id)).model_dump(mode="json")
    if terminal is None:
        assert record_after["status"]=="failed" and record_after["finalize_metrics"]["failure_reason"]=="browser_resource_recovered"
    else:
        assert record_after==record_before
    session=(await h.sessions.list(lease.session_id))[0]
    assert session.status.value=="released" and session.metadata["allocation_id"]==allocation_id
    original_session=(await h.sessions.list(h.lease.session_id))[0]
    assert original_session.status.value=="active" and (await h.manager.usage_snapshot())["global:all"]==1
    before=originals(h)
    projection=projection_snapshot(h)
    await resources.request_close(scope,allocation_id=allocation_id)
    assert originals(h)==before and projection_snapshot(h)==projection


@pytest.mark.asyncio
async def test_explicit_old_close_preserves_new_redis_owner_and_session(browser_inventory):
    h=browser_inventory
    resources=close_manager(h)
    await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id)
    lease=await h.manager.acquire(resource_type="browser",resource_id=h.lease.resource_id,worker_id="replacement",
        session_id=h.lease.session_id,lease_seconds=60)
    allocation_id=uuid4().hex
    generation=await h.allocations.prepare(allocation_id,lease,namespace=h.prefix,
        host_id=h.settings.orchestration.resource_browser_host_id,session_name=h.lease.resource_id)
    assert await h.manager.prepare_allocation(lease,allocation_id) and await h.manager.bind(lease,allocation_id)
    await h.sessions.save(SessionResourceRecord(session_id=h.lease.session_id,kind=SessionResourceKind.browser_session,
        resource_key=h.lease.resource_id,metadata={"allocation_id":allocation_id,"allocation_generation":generation}))
    key=h.manager._lease_key("browser",h.lease.resource_id)
    owner=await h.manager._client.get(key)
    before=originals(h)
    projection=projection_snapshot(h)
    calls=[]
    async def forbidden_handle(): calls.append("handle")
    await resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id,close_handle=forbidden_handle)
    assert not calls and originals(h)==before and projection_snapshot(h)==projection
    assert await h.manager._client.get(key)==owner and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
async def test_foreign_host_explicit_close_only_waits_for_original_owner_receipt(browser_inventory,monkeypatch):
    h=browser_inventory
    settings=h.settings.model_copy(deep=True)
    settings.orchestration.resource_browser_host_id="foreign-close-observer"
    settings.orchestration.resource_browser_cleanup_timeout_seconds=5
    resources=BrowserResourceManager(settings,lease_manager=h.manager,allocations=h.allocations)
    observed=asyncio.Event()
    completed=PostgresResourceCleanupStore.completed
    async def observe(*args,**kwargs):
        result=await completed(*args,**kwargs)
        observed.set()
        return result
    monkeypatch.setattr(PostgresResourceCleanupStore,"completed",observe)
    calls=[]
    async def forbidden_handle(): calls.append("foreign_handle")
    operation=asyncio.create_task(resources.request_close(h.lease.resource_id,allocation_id=h.allocation_id,
        close_handle=forbidden_handle))
    try:
        await asyncio.wait_for(observed.wait(),5)
        assert not operation.done() and not calls and h.process.poll() is None
        worker=RedisTaskWorker(h.queue,consumer="actual-owner-close",reclaim_idle_ms=1,block_ms=5,
            handler=ResourceCleanupTaskHandler(h.store,{"browser":BrowserResourceCleanup(h.settings,
                allocations=h.allocations,namespace=h.prefix)},manager=h.manager))
        assert await worker.run_once()==1
        before=originals(h)
        projection=projection_snapshot(h)
        await asyncio.wait_for(operation,5)
        assert not calls and originals(h)==before and projection_snapshot(h)==projection
        assert not await h.manager.usage_snapshot()
    finally:
        if not operation.done(): operation.cancel()
        await asyncio.gather(operation,return_exceptions=True)


@pytest.mark.asyncio
async def test_instance_delivery_does_not_close_allocation_handle(browser_inventory):
    from test_browser_cleanup_query import process_delivery
    h=browser_inventory
    calls=[]
    async def forbidden_handle(): calls.append("allocation_handle")
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix,close_handle=forbidden_handle)
    projection=projection_snapshot(h)
    await ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)(process_delivery(h))
    assert not calls and h.process.poll() is not None and projection_snapshot(h)==projection
    assert (await h.manager.usage_snapshot())["global:all"]==1
