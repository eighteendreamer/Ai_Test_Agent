"""Real Redis/PG admission results stay owned through cancellation handoff."""
import asyncio
import json
import multiprocessing
import queue as process_queue
from types import SimpleNamespace
from unittest.mock import AsyncMock
from dataclasses import replace
from uuid import uuid4

import pytest

from test_browser_cleanup_query import browser_query,browser_inventory,originals,start_later_helper
from test_browser_close_receipt import close_manager
from test_recorder_playwright_managed import FakeManagedContext,FakeManagedPage
from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.core.request_context import bind_request_context
from src.runtime.resource_lease_manager import ExpiredResourceLease,ResourceUnavailable
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.core.config import Settings
from src.runtime.browser_resource_manager import BrowserResourceManager
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.application.context.mcp_runtime_service import MCPRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from psycopg import sql


@pytest.fixture(autouse=True)
def isolate_cleanup_stream(browser_inventory):
    h=browser_inventory
    h.source_queue=h.queue
    h.queue=h.inventory_queue


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["claim","prepare","allocation","bind","return"])
@pytest.mark.parametrize("trigger",["cancel","shutdown"])
async def test_cancelled_admission_keeps_exact_result_and_never_launches(browser_inventory,tmp_path,window,trigger,monkeypatch):
    h=browser_inventory
    scope="admission-"+uuid4().hex[:12]
    resources=close_manager(h)
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("cancelled admission launched a driver"))
    entered,resume=asyncio.Event(),asyncio.Event()
    results=[]
    owner_object,name={"claim":(h.manager,"acquire"),"prepare":(h.allocations,"prepare"),
        "allocation":(h.manager,"prepare_allocation"),"bind":(h.manager,"bind"),"return":(resources,"acquire")}[window]
    original=getattr(owner_object,name)
    async def pause(*args,**kwargs):
        value=await original(*args,**kwargs)
        results.append(value)
        entered.set()
        await resume.wait()
        return value
    monkeypatch.setattr(owner_object,name,pause)
    before=originals(h)
    usage_before=await h.manager.usage_snapshot()
    with bind_request_context(session_id=h.lease.session_id):
        owner=asyncio.create_task(runtime.open_context(scope,tmp_path,url="about:blank",open_args=[]))
    shutdown=None
    try:
        await asyncio.wait_for(entered.wait(),10)
        if trigger=="cancel": owner.cancel()
        else: shutdown=asyncio.create_task(runtime.close())
        for _ in range(10): await asyncio.sleep(0)
        assert not owner.done(),"caller discarded its still-pending admission result"
        if shutdown is not None: assert not shutdown.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(owner,15)
        if shutdown is not None: await asyncio.wait_for(shutdown,15)
        runtime._start_playwright.assert_not_awaited()
        assert not runtime._sessions and not runtime._commands and not runtime._close_requests
        allocation=await h.allocations.get_for_scope(scope,namespace=h.prefix)
        assert allocation is not None and allocation["processes"]==[]
        lease=ExpiredResourceLease.from_payload(allocation["lease_record"])
        report=await h.store.reconcile("task_cleanup_"+lease.lease_token,lease,namespace=h.prefix)
        assert report.status=="completed" and report.attempts==1
        assert await h.manager.get(resource_type="browser",resource_id="browser:"+scope) is None
        assert await h.manager.usage_snapshot()==usage_before
        after=originals(h)
        assert [r for r in after["receipt"] if r["record"]["task_id"]==h.task.payload["task_id"]]==before["receipt"]
        assert h.process.poll() is None
        assert next(r for r in after["allocation"] if r["record"]["allocation_id"]==h.allocation_id) in before["allocation"]
    finally:
        resume.set()
        await asyncio.gather(owner,*([shutdown] if shutdown is not None else []),return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_lost_admission_owner_cannot_send_driver_start(browser_inventory,tmp_path):
    h=browser_inventory
    scope="lost-admission-"+uuid4().hex[:12]
    resources=close_manager(h)
    acquire=resources.acquire
    admitted=[]
    async def lose(*args,**kwargs):
        allocation=await acquire(*args,**kwargs)
        admitted.append(allocation)
        assert await h.manager.retire(allocation.lease)
        return allocation
    resources.acquire=lose
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("lost owner started a driver"))
    usage=await h.manager.usage_snapshot()
    try:
        with bind_request_context(session_id=h.lease.session_id):
            with pytest.raises(ResourceUnavailable,match="browser_lease_lost"):
                await runtime.open_context(scope,tmp_path,url="about:blank",open_args=[])
        runtime._start_playwright.assert_not_awaited()
        assert await h.manager.usage_snapshot()==usage and h.process.poll() is None
    finally:
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage",["driver","browser","persistent","context","page"])
async def test_lost_owner_between_creation_steps_cannot_dispatch_next_step(browser_inventory,tmp_path,stage):
    h=browser_inventory
    scope="creation-owner-"+uuid4().hex[:12]
    resources=close_manager(h)
    acquire=resources.acquire
    admitted=[]
    calls=[]
    async def acquire_original(*args,**kwargs):
        value=await acquire(*args,**kwargs)
        admitted.append(value)
        return value
    resources.acquire=acquire_original
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    context=FakeManagedContext([])
    context.close=AsyncMock()
    page=FakeManagedPage()
    browser=SimpleNamespace(close=AsyncMock())
    driver=SimpleNamespace(stop=AsyncMock())
    async def step(name,value):
        calls.append(name)
        if stage==name:
            marker=SimpleNamespace(environment=admitted[0].environment,helpers=h.helpers)
            await start_later_helper(marker)
            assert await h.manager.retire(admitted[0].lease)
        return value
    async def start(**kwargs): return await step("driver",driver)
    async def launch(**kwargs): return await step("browser",browser)
    async def persistent(*args,**kwargs): return await step("persistent",context)
    async def new_context(**kwargs): return await step("context",context)
    async def new_page(): return await step("page",page)
    driver.chromium=SimpleNamespace(launch=launch,launch_persistent_context=persistent)
    browser.new_context=new_context
    context.new_page=new_page
    runtime._start_playwright=start
    # This test deliberately substitutes the driver; native scope persistence
    # is independently exercised with the real SDK and Chromium.
    resources.register_process_scope=AsyncMock(return_value=None)
    resources.close_process_scope=AsyncMock(return_value=None)
    usage=await h.manager.usage_snapshot()
    try:
        with bind_request_context(session_id=h.lease.session_id):
            with pytest.raises(ResourceUnavailable,match="browser_lease_lost"):
                await runtime.open_context(scope,tmp_path,url="about:blank",
                    open_args=["--persistent"] if stage=="persistent" else [])
        assert calls=={"driver":["driver"],"browser":["driver","browser"],"persistent":["driver","persistent"],
            "context":["driver","browser","context"],"page":["driver","browser","context","page"]}[stage]
        driver.stop.assert_awaited_once()
        assert all(p.poll() is not None for p in h.helpers[1:]) and h.process.poll() is None
        assert not runtime._sessions and await h.manager.usage_snapshot()==usage
        lease=ExpiredResourceLease.from_payload((await h.allocations.get_for_scope(scope,namespace=h.prefix))["lease_record"])
        report=await h.store.reconcile("task_cleanup_"+lease.lease_token,lease,namespace=h.prefix)
        assert report.status=="completed" and report.attempts==1
    finally:
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_second_cancel_and_lost_ack_keep_original_admission_target(browser_inventory,tmp_path,monkeypatch):
    h=browser_inventory
    scope="admission-ack-"+uuid4().hex[:12]
    resources=close_manager(h)
    acquire=resources.acquire
    admitted=[]
    entered,resume=asyncio.Event(),asyncio.Event()
    async def delayed(*args,**kwargs):
        value=await acquire(*args,**kwargs)
        admitted.append(value)
        entered.set()
        await resume.wait()
        return value
    resources.acquire=delayed
    finish=PostgresResourceCleanupStore.finish
    async def lose_ack(store,*args,**kwargs):
        await finish(store,*args,**kwargs)
        raise ConnectionError("controlled admission cleanup acknowledgement loss")
    monkeypatch.setattr(PostgresResourceCleanupStore,"finish",lose_ack)
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("stopped admission started a driver"))
    with bind_request_context(session_id=h.lease.session_id):
        owner=asyncio.create_task(runtime.open_context(scope,tmp_path,url="about:blank",open_args=[]))
    try:
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        for _ in range(20): await asyncio.sleep(0)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await owner
        assert scope in runtime._close_requests and not runtime._close_requests[scope].task.done()
        cleanup=runtime._close_requests[scope].task
        resume.set()
        settled,pending=await asyncio.wait({cleanup},timeout=15)
        assert cleanup in settled and not pending and isinstance(cleanup.exception(),ConnectionError)
        monkeypatch.setattr(PostgresResourceCleanupStore,"finish",finish)
        old=admitted[0]
        await resources.request_close(scope,allocation_id=old.allocation_id)
        replacement=await h.manager.acquire(resource_type="browser",resource_id="browser:"+scope,
            worker_id="replacement",session_id=h.lease.session_id,lease_seconds=60)
        allocation_id=uuid4().hex
        await h.allocations.prepare(allocation_id,replacement,namespace=h.prefix,
            host_id=h.settings.orchestration.resource_browser_host_id,session_name=scope)
        assert await h.manager.prepare_allocation(replacement,allocation_id)
        assert await h.manager.bind(replacement,allocation_id)
        before=originals(h)
        key=h.manager._lease_key("browser","browser:"+scope)
        replacement_owner=await h.manager._client.get(key)
        usage=await h.manager.usage_snapshot()
        await runtime.close()
        assert originals(h)==before and await h.manager._client.get(key)==replacement_owner
        assert await h.manager.usage_snapshot()==usage and h.process.poll() is None
        runtime._start_playwright.assert_not_awaited()
    finally:
        resume.set()
        await asyncio.gather(owner,return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


def admission_worker(settings_data,prefix,scope,window,path,entered,trace):
    async def run():
        from pathlib import Path
        settings=Settings.model_validate(settings_data)
        settings.orchestration.resource_default_lease_seconds=3
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
        resources=BrowserResourceManager(settings,lease_manager=manager)
        runtime=PythonPlaywrightCliRuntime(settings,resource_manager=resources)
        async def forbidden():
            trace.put("forbidden_driver_started")
            raise AssertionError("interrupted admission sent driver startup")
        runtime._start_playwright=forbidden
        obj,name={"claim":(manager,"acquire"),"prepare":(resources._allocations,"prepare"),
            "allocation":(manager,"prepare_allocation"),"bind":(manager,"bind")}[window]
        original=getattr(obj,name)
        async def pause(*args,**kwargs):
            result=await original(*args,**kwargs)
            trace.put("admission_"+window+"_committed")
            entered.set()
            await asyncio.Event().wait()
            return result
        setattr(obj,name,pause)
        await manager.connect()
        try:
            with bind_request_context(session_id="controlled-query-session"):
                await runtime.open_context(scope,Path(path),url="about:blank",open_args=[])
        finally:
            await manager.close()
    trace.put("admission_worker_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["claim","prepare","allocation","bind"])
async def test_independent_admission_kill_uses_original_expiry_and_worker(browser_inventory,tmp_path,window,request):
    h=browser_inventory
    scope="admission-kill-"+uuid4().hex[:12]
    ctx=multiprocessing.get_context("spawn")
    entered,trace=ctx.Event(),ctx.Queue()
    child=ctx.Process(target=admission_worker,args=(h.settings.model_dump(mode="json"),h.prefix,
        scope,window,str(tmp_path),entered,trace))
    before=originals(h)
    usage=await h.manager.usage_snapshot()
    child.start()
    try:
        assert await asyncio.to_thread(entered.wait,25),f"admission window not reached; exit={child.exitcode}"
        original=await h.manager.get(resource_type="browser",resource_id="browser:"+scope)
        assert original is not None
        allocation=await h.allocations.get_for_scope(scope,namespace=h.prefix)
        assert (allocation is None)==(window=="claim")
        if allocation is not None: assert allocation["processes"]==[]
    finally:
        if child.is_alive(): child.terminate()
        await asyncio.to_thread(child.join,10)
        events=[]
        while True:
            try: events.append(trace.get_nowait())
            except process_queue.Empty: break
        request.node.user_properties.append(("admission_worker_trace",json.dumps(events)))
        trace.close()
    assert not child.is_alive() and child.exitcode!=0 and "forbidden_driver_started" not in events
    deadline=asyncio.get_running_loop().time()+8
    expired=[]
    while not expired and asyncio.get_running_loop().time()<deadline:
        expired=await h.manager.reap_expired(limit=10)
        if not expired: await asyncio.sleep(.1)
    assert len(expired)==1 and expired[0].lease_token==original["lease_token"]
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    worker=RedisTaskWorker(h.queue,consumer="admission-recovery",reclaim_idle_ms=60000,block_ms=5,
        handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager))
    assert await worker.run_once()==1
    lease=expired[0]
    report=await h.store.reconcile("task_cleanup_"+lease.lease_token,lease,namespace=h.prefix)
    assert report.status=="completed"
    assert report.terminal_status==("completed" if window in {"allocation","bind"} else "skipped")
    assert report.attempts==1 and await h.manager.usage_snapshot()==usage
    assert (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==0
    assert (await h.source_queue._client.xpending(h.source_queue.stream,h.source_queue.group))["pending"]==1
    after=originals(h)
    assert [r for r in after["receipt"] if r["record"]["task_id"]==h.task.payload["task_id"]]==before["receipt"]
    assert h.process.poll() is None
    if allocation is not None:
        assert (await h.allocations.get_for_scope(scope,namespace=h.prefix))==allocation


@pytest.mark.asyncio
@pytest.mark.parametrize("entry",["runtime","mcp"])
async def test_explicit_close_during_admission_stops_before_driver_and_keeps_original_target(browser_inventory,tmp_path,entry):
    h=browser_inventory
    scope="admission-explicit-"+uuid4().hex[:12]
    resources=close_manager(h)
    claim=h.manager.acquire
    entered,resume=asyncio.Event(),asyncio.Event()
    async def delayed_claim(*args,**kwargs):
        result=await claim(*args,**kwargs)
        entered.set()
        await resume.wait()
        return result
    h.manager.acquire=delayed_claim
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("explicitly closed admission launched driver"))
    service=MCPRuntimeService.__new__(MCPRuntimeService)
    service._playwright_cli=runtime
    service.browser_resources=resources
    usage=await h.manager.usage_snapshot()
    with bind_request_context(session_id=h.lease.session_id):
        owner=asyncio.create_task(runtime.open_context(scope,tmp_path,url="about:blank",open_args=[]))
    close=None
    try:
        await asyncio.wait_for(entered.wait(),10)
        close=asyncio.create_task(runtime.close_session(scope) if entry=="runtime" else service.close_browser_session(scope))
        for _ in range(20): await asyncio.sleep(0)
        assert not close.done(),"close ignored its original in-flight admission"
        resume.set()
        with pytest.raises(ResourceUnavailable,match="browser_startup_stopped"):
            await asyncio.wait_for(owner,15)
        await asyncio.wait_for(close,15)
        runtime._start_playwright.assert_not_awaited()
        assert not runtime._sessions and await h.manager.usage_snapshot()==usage and h.process.poll() is None
    finally:
        resume.set()
        await asyncio.gather(owner,*([close] if close is not None else []),return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing",[True,False])
async def test_original_prebind_delivery_and_full_alias_share_one_cleanup(browser_inventory,missing):
    h=browser_inventory
    partial={**h.task.payload,"external_resource_id":None}
    if missing: partial.pop("external_resource_id")
    original=dict(partial)
    lease=ExpiredResourceLease.from_payload(partial)
    assert lease.external_resource_id==lease.allocation_id==h.allocation_id
    handler=ResourceCleanupTaskHandler(h.store,{"browser":BrowserResourceCleanup(h.settings,
        allocations=h.allocations,namespace=h.prefix)},manager=h.manager)
    await handler(replace(h.task,payload=partial))
    before=originals(h)
    assert partial==original and h.process.poll() is not None and not await h.manager.usage_snapshot()
    await handler(h.task)
    assert originals(h)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("status",["running","failed","completed"])
async def test_existing_prebind_receipt_is_not_rewritten_or_reexecuted(browser_inventory,status):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original",namespace=h.prefix)
    if status!="running":
        await h.store.finish(task_id,worker_id="original",status=status,
            error_type="ConnectionError" if status=="failed" else None,lease=h.lease)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET record=(record-'result_commit'-'receipt_schema_version') || %s::jsonb WHERE task_id=%s").format(
            h.store._table),(json.dumps({"external_resource_id":None}),task_id))
    before=originals(h)
    handler=ResourceCleanupTaskHandler(h.store,{"browser":BrowserResourceCleanup(h.settings,
        allocations=h.allocations,namespace=h.prefix)},manager=h.manager)
    with pytest.raises(ValueError,match="identity|binding"):
        await handler(h.task)
    assert originals(h)==before and h.process.poll() is None and (await h.manager.usage_snapshot())["global:all"]==1


def test_prebind_resolution_never_overrides_explicit_external_or_process_identity():
    common=dict(resource_id="browser:source",resource_type="browser",worker_id="source",
        lease_token="controlled-source",allocation_id="a"*32)
    assert ExpiredResourceLease.from_payload({**common,"external_resource_id":"b"*32}).external_resource_id=="b"*32
    with pytest.raises(ValueError,match="original browser allocation"):
        ExpiredResourceLease.from_payload({**common,"schema_version":2,"browser_process_pid":123,
            "browser_process_created_at":123.0})


@pytest.mark.asyncio
@pytest.mark.parametrize('entry',['runtime','mcp'])
async def test_exact_allocation_close_waits_for_its_admission_and_stops_driver(browser_inventory,tmp_path,entry):
    h=browser_inventory
    resources=close_manager(h)
    scope='admission-exact-'+uuid4().hex[:12]
    prepare=h.allocations.prepare
    entered,resume=asyncio.Event(),asyncio.Event()
    async def delayed(*args,**kwargs):
        result=await prepare(*args,**kwargs)
        entered.set()
        await resume.wait()
        return result
    h.allocations.prepare=delayed
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError('exact close sent driver'))
    service=MCPRuntimeService.__new__(MCPRuntimeService)
    service.browser_resources=resources
    service._playwright_cli=runtime
    with bind_request_context(session_id=h.lease.session_id):
        owner=asyncio.create_task(runtime.open_context(scope,tmp_path,url='about:blank',open_args=[]))
    close=None
    try:
        await asyncio.wait_for(entered.wait(),10)
        allocation=await h.allocations.get_for_scope(scope,namespace=h.prefix)
        allocation_id=allocation['allocation_id']
        close=asyncio.create_task(runtime.close_session(scope,allocation_id=allocation_id) if entry=='runtime'
            else service.close_browser_session(scope,allocation_id=allocation_id))
        for _ in range(20): await asyncio.sleep(0)
        assert not close.done(),'exact close ignored an in-flight matching admission'
        resume.set()
        with pytest.raises(ResourceUnavailable,match='browser_startup_stopped'):
            await asyncio.wait_for(owner,15)
        await asyncio.wait_for(close,15)
        runtime._start_playwright.assert_not_awaited()
        assert h.process.poll() is None
    finally:
        resume.set()
        await asyncio.gather(owner,*([close] if close is not None else []),return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('entry',['runtime','mcp'])
async def test_different_allocation_close_cannot_stop_pending_admission(browser_inventory,tmp_path,entry):
    h=browser_inventory
    resources=close_manager(h)
    resources.started=AsyncMock()
    scope='admission-different-'+uuid4().hex[:12]
    prepare=h.allocations.prepare
    entered,resume=asyncio.Event(),asyncio.Event()
    async def delayed(*args,**kwargs):
        result=await prepare(*args,**kwargs)
        entered.set()
        await resume.wait()
        return result
    h.allocations.prepare=delayed
    context=FakeManagedContext([FakeManagedPage()])
    context.close=AsyncMock()
    driver=SimpleNamespace(stop=AsyncMock(),chromium=SimpleNamespace(
        launch_persistent_context=AsyncMock(return_value=context)))
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=AsyncMock(return_value=driver)
    resources.register_process_scope=AsyncMock(return_value=None)
    resources.close_process_scope=AsyncMock(return_value=None)
    service=MCPRuntimeService.__new__(MCPRuntimeService)
    service.browser_resources=resources
    service._playwright_cli=runtime
    with bind_request_context(session_id=h.lease.session_id):
        owner=asyncio.create_task(runtime.open_context(scope,tmp_path,url='about:blank',open_args=['--persistent']))
    close=None
    try:
        await asyncio.wait_for(entered.wait(),10)
        wrong=uuid4().hex
        close=asyncio.create_task(runtime.close_session(scope,allocation_id=wrong) if entry=='runtime'
            else service.close_browser_session(scope,allocation_id=wrong))
        resume.set()
        await asyncio.wait_for(close,15)
        session=await asyncio.wait_for(owner,15)
        assert not session.stop_requested
        assert session.allocation.allocation_id!=wrong
        context.close.assert_not_awaited()
        driver.stop.assert_not_awaited()
        assert h.process.poll() is None
    finally:
        resume.set()
        await asyncio.gather(owner,*([close] if close is not None else []),return_exceptions=True)
        await runtime.close()
