"""Cancellation and supervision use the same durable cleanup as explicit close."""
import asyncio
import gc
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from test_browser_cleanup_query import browser_query,browser_inventory,originals,start_later_helper
from test_browser_close_receipt import close_manager
from test_python_playwright_lifecycle import ControlledRuntime
from test_recorder_playwright_managed import FakeManagedContext,FakeManagedPage
from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.runtime.resource_lease_manager import ResourceUnavailable
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger",["public_close","shutdown","cancel","watch"])
@pytest.mark.parametrize("status",["running","failed","completed"])
async def test_lifecycle_close_never_bypasses_original_cleanup(browser_inventory,tmp_path,trigger,status):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease)
    resources=close_manager(h)
    runtime._resource_manager=resources
    await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="original",namespace=h.prefix)
    if status!="running":
        await h.store.finish(h.task.payload["task_id"],worker_id="original",status=status,
            error_type="ConnectionError" if status=="failed" else None,lease=h.lease)
    before=originals(h)
    usage_before=await h.manager.usage_snapshot()
    try:
        if trigger=="watch":
            resources.watch=AsyncMock(side_effect=ResourceUnavailable("browser_lease_lost"))
            await runtime._watch_lease(session)
        elif trigger=="cancel":
            owner=asyncio.create_task(runtime.run(scope,["hold"],tmp_path))
            await runtime.entered.wait()
            owner.cancel()
            with pytest.raises((asyncio.CancelledError,ResourceUnavailable)):
                await owner
        elif status=="completed":
            await (runtime.close() if trigger=="shutdown" else runtime.close_session(scope))
        else:
            with pytest.raises(ResourceUnavailable):
                await (runtime.close() if trigger=="shutdown" else runtime.close_session(scope))
        session.context.close.assert_not_awaited()
        session.browser.close.assert_not_awaited()
        session.playwright.stop.assert_not_awaited()
        assert originals(h)==before and h.process.poll() is None
        assert runtime._sessions[scope] is session
        assert await h.manager.usage_snapshot()==({} if status=="completed" else usage_before)
    finally:
        # Test-owned handles have no real Playwright transport; fixture teardown
        # closes its own helper, without changing the persisted unknown receipt.
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("stage",["driver","browser","persistent","context","page"])
async def test_cancelled_startup_retains_late_creation_until_receipt_owned_cleanup(browser_inventory,tmp_path,stage):
    h=browser_inventory
    resources=close_manager(h)
    allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease,environment=h.environment)
    resources.acquire=AsyncMock(return_value=allocation)
    # This pre-existing creation-window fixture supplies a retired cleanup
    # source. Real startup lease checks live in test_browser_admission_lifecycle.
    resources.validate=AsyncMock()
    resources.register_process_scope=AsyncMock(return_value=None)
    resources.close_process_scope=AsyncMock(return_value=None)
    resources.started=AsyncMock()
    async def watch(_): await asyncio.Event().wait()
    resources.watch=watch
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    entered,resume=asyncio.Event(),asyncio.Event()
    remote=[]
    page=FakeManagedPage()
    context=FakeManagedContext([page])
    context.close=AsyncMock()
    browser=SimpleNamespace(close=AsyncMock())
    driver=SimpleNamespace(stop=AsyncMock())
    async def creation(kind,value):
        if stage!=kind:
            return value
        async def complete():
            entered.set()
            await resume.wait()
            await start_later_helper(h)
            return value
        operation=asyncio.create_task(complete())
        remote.append(operation)
        return await asyncio.shield(operation)
    async def launch(**kwargs): return await creation("browser",browser)
    async def persistent(*args,**kwargs): return await creation("persistent",context)
    async def new_context(**kwargs): return await creation("context",context)
    async def new_page(): return await creation("page",page)
    async def start(**kwargs): return await creation("driver",driver)
    driver.chromium=SimpleNamespace(launch=launch,launch_persistent_context=persistent)
    browser.new_context=new_context
    context.new_page=new_page
    if stage=="page": context.pages=[]
    runtime._start_playwright=start
    owner=asyncio.create_task(runtime.open_context(h.lease.resource_id,tmp_path,url="about:blank",
        open_args=["--persistent"] if stage=="persistent" else []))
    try:
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        for _ in range(10): await asyncio.sleep(0)
        driver.stop.assert_not_awaited()
        assert not owner.done(),"cleanup reported completion before its own creation settled"
        resume.set()
        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(owner,15)
        driver.stop.assert_awaited_once()
        assert all(process.poll() is not None for process in h.helpers)
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
        assert report.status=="completed" and report.attempts==1
        assert not await h.manager.usage_snapshot() and not runtime._sessions
        resources.started.assert_not_awaited()
    finally:
        resume.set()
        await asyncio.gather(*remote,return_exceptions=True)
        await asyncio.gather(owner,return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_second_cancel_keeps_one_receipt_owned_cleanup_until_shutdown(browser_inventory,tmp_path):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease)
    runtime._resource_manager=close_manager(h)
    entered,resume=asyncio.Event(),asyncio.Event()
    async def slow_close():
        entered.set()
        await resume.wait()
    session.context.close.side_effect=slow_close
    owner=asyncio.create_task(runtime.run(scope,["hold"],tmp_path))
    try:
        await runtime.entered.wait()
        owner.cancel()
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await owner
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
        assert report.receipt_status=="running" and report.attempts==1
        shutdown=asyncio.create_task(runtime.close())
        for _ in range(10): await asyncio.sleep(0)
        assert not shutdown.done()
        resume.set()
        await asyncio.wait_for(shutdown,15)
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
        assert report.status=="completed" and report.attempts==1
        session.context.close.assert_awaited_once()
        session.browser.close.assert_awaited_once()
        session.playwright.stop.assert_awaited_once()
        assert h.process.poll() is not None and not await h.manager.usage_snapshot()
    finally:
        resume.set()
        await asyncio.gather(owner,return_exceptions=True)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_cancelled_request_observes_cleanup_refusal_without_unhandled_task(browser_inventory,tmp_path):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,["noop"],tmp_path)
    runtime._sessions[scope].allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease)
    runtime._resource_manager=close_manager(h)
    await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="original",namespace=h.prefix)
    loop=asyncio.get_running_loop()
    previous=loop.get_exception_handler()
    errors=[]
    loop.set_exception_handler(lambda _,context:errors.append(context["message"]))
    try:
        owner=asyncio.create_task(runtime.run(scope,["hold"],tmp_path))
        await runtime.entered.wait()
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await owner
        gc.collect()
        await asyncio.sleep(0)
        assert not errors,errors
        assert h.process.poll() is None and (await h.manager.usage_snapshot())["global:all"]==1
    finally:
        loop.set_exception_handler(previous)
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_shutdown_after_close_ack_loss_keeps_original_allocation_target(browser_inventory,tmp_path,monkeypatch):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease)
    resources=close_manager(h)
    runtime._resource_manager=resources
    finish=PostgresResourceCleanupStore.finish
    async def lose_ack(store,*args,**kwargs):
        await finish(store,*args,**kwargs)
        raise ConnectionError("controlled result acknowledgement loss")
    monkeypatch.setattr(PostgresResourceCleanupStore,"finish",lose_ack)
    try:
        with pytest.raises(ConnectionError): await runtime.close_session(scope)
        assert scope not in runtime._sessions and h.process.poll() is not None
        monkeypatch.setattr(PostgresResourceCleanupStore,"finish",finish)
        await resources.request_close(scope,allocation_id=h.allocation_id)
        replacement=await h.manager.acquire(resource_type="browser",resource_id=scope,worker_id="replacement",
            session_id=h.lease.session_id,lease_seconds=60)
        allocation_id=uuid4().hex
        await h.allocations.prepare(allocation_id,replacement,namespace=h.prefix,
            host_id=h.settings.orchestration.resource_browser_host_id,session_name=scope)
        assert await h.manager.prepare_allocation(replacement,allocation_id)
        assert await h.manager.bind(replacement,allocation_id)
        before=originals(h)
        owner=await h.manager._client.get(h.manager._lease_key("browser",scope))
        usage=await h.manager.usage_snapshot()
        await runtime.close()
        assert originals(h)==before
        assert await h.manager._client.get(h.manager._lease_key("browser",scope))==owner
        assert await h.manager.usage_snapshot()==usage
        session.context.close.assert_awaited_once()
    finally:
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
async def test_unknown_cleanup_does_not_leave_late_startup_exception_unobserved(browser_inventory,tmp_path):
    h=browser_inventory
    resources=close_manager(h)
    resources.acquire=AsyncMock(return_value=SimpleNamespace(allocation_id=h.allocation_id,
        lease=h.lease,environment=h.environment))
    resources.validate=AsyncMock()
    resources.register_process_scope=AsyncMock(return_value=None)
    resources.close_process_scope=AsyncMock(return_value=None)
    async def watch(_): await asyncio.Event().wait()
    resources.watch=watch
    await h.store.begin(h.task.payload['task_id'],h.lease,worker_id='original',namespace=h.prefix)
    before=originals(h)
    entered,resume=asyncio.Event(),asyncio.Event()
    driver=SimpleNamespace(stop=AsyncMock())
    async def start(**kwargs):
        entered.set()
        await resume.wait()
        return driver
    runtime=PythonPlaywrightCliRuntime(h.settings,resource_manager=resources)
    runtime._start_playwright=start
    loop=asyncio.get_running_loop()
    previous=loop.get_exception_handler()
    errors=[]
    def on_error(_,context):
        future=context.get('future')
        errors.append((context['message'],future.get_coro().__qualname__ if isinstance(future,asyncio.Task) else None))
    loop.set_exception_handler(on_error)
    owner=asyncio.create_task(runtime.open_context(h.lease.resource_id,tmp_path,url='about:blank',open_args=[]))
    try:
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await owner
        session=runtime._sessions[h.lease.resource_id]
        resume.set()
        settled,pending=await asyncio.wait({session.startup},timeout=10)
        assert settled and not pending
        session.lease_watch.cancel()
        await asyncio.gather(session.lease_watch,return_exceptions=True)
        await asyncio.gather(owner,return_exceptions=True)
        driver.stop.assert_not_awaited()
        assert originals(h)==before and h.process.poll() is None
        assert (await h.manager.usage_snapshot())['global:all']==1
        session=None
        settled=None
        pending=None
        owner=None
        runtime=None
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
        assert not errors,errors
    finally:
        loop.set_exception_handler(previous)
        resume.set()
        if owner is not None: await asyncio.gather(owner,return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelled_shutdown_observes_its_late_cleanup_refusal(browser_inventory,tmp_path):
    h=browser_inventory
    runtime=ControlledRuntime()
    scope=h.lease.resource_id
    await runtime.run(scope,['noop'],tmp_path)
    runtime._sessions[scope].allocation=SimpleNamespace(allocation_id=h.allocation_id,lease=h.lease)
    resources=close_manager(h)
    runtime._resource_manager=resources
    await h.store.begin(h.task.payload['task_id'],h.lease,worker_id='original',namespace=h.prefix)
    before=originals(h)
    entered,resume=asyncio.Event(),asyncio.Event()
    request_close=resources.request_close
    async def delayed(*args,**kwargs):
        entered.set()
        await resume.wait()
        await request_close(*args,**kwargs)
    resources.request_close=delayed
    loop=asyncio.get_running_loop()
    previous=loop.get_exception_handler()
    errors=[]
    def on_error(_,context):
        future=context.get('future')
        errors.append((context['message'],future.get_coro().__qualname__ if isinstance(future,asyncio.Task) else None))
    loop.set_exception_handler(on_error)
    owner=asyncio.create_task(runtime.close())
    try:
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await owner
        resume.set()
        settled,pending=await asyncio.wait({runtime._shutdown_task},timeout=10)
        assert settled and not pending
        assert originals(h)==before and h.process.poll() is None
        assert (await h.manager.usage_snapshot())['global:all']==1
        owner=None
        runtime=None
        settled=None
        pending=None
        resources.request_close=request_close
        gc.collect()
        await asyncio.sleep(0)
        gc.collect()
        assert not errors,errors
    finally:
        loop.set_exception_handler(previous)
        resume.set()
        if owner is not None: await asyncio.gather(owner,return_exceptions=True)
