"""Official installed Playwright driver only; never launches Chromium."""
import asyncio
import json
import multiprocessing
import sys
from pathlib import Path

import psutil
import pytest

from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.core.config import get_settings
from test_windows_browser_process_scope import live,cleanup

pytestmark=pytest.mark.skipif(sys.platform!="win32",reason="requires Windows Job Objects")


async def protocol_roundtrip(driver):
    # Installed _fetch.py sends newRequest/storageState/dispose to the driver.
    # No HTTP request or browser is created by these three public operations.
    context=await driver.request.new_context()
    try:
        assert await context.storage_state()=={"cookies":[],"origins":[]}
    finally:
        await context.dispose()


@pytest.mark.asyncio
async def test_real_driver_uses_creation_scope_and_public_sdk_protocol():
    runtime=PythonPlaywrightCliRuntime(get_settings())
    driver=await runtime._start_playwright()
    transport=driver._impl_obj._connection._transport
    try:
        assert hasattr(transport,"job_scope"),"official driver has no creation-time process scope"
        import win32job
        assert win32job.IsProcessInJob(transport._proc.native._handle,transport.job_scope._job)
        pid=transport._proc.pid
        identity={"pid":pid,"created_at":psutil.Process(pid).create_time()}
        await protocol_roundtrip(driver)
        assert live(identity) and transport.job_scope.active_processes()>=1
        await driver.stop()
        assert transport.job_scope.closed and not live(identity)
    finally:
        await driver.stop()


def real_driver_worker(path,window,ready):
    async def run():
        from src.runtime.windows_process_scope import WindowsProcessScope
        runtime=PythonPlaywrightCliRuntime(get_settings())
        if window=="created":
            spawn=WindowsProcessScope.spawn
            def pause(scope,*args,**kwargs):
                child=spawn(scope,*args,**kwargs)
                Path(path).write_text(json.dumps({"pid":child.pid,
                    "created_at":psutil.Process(child.pid).create_time()}),encoding="utf-8")
                ready.set()
                import threading
                threading.Event().wait(30)
                raise TimeoutError("controlled driver creation window expired")
            WindowsProcessScope.spawn=pause
        driver=await runtime._start_playwright()
        transport=driver._impl_obj._connection._transport
        Path(path).write_text(json.dumps({"pid":transport._proc.pid,
            "created_at":psutil.Process(transport._proc.pid).create_time()}),encoding="utf-8")
        ready.set()
        await asyncio.Event().wait()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["created","ready"])
async def test_real_driver_owner_kill_closes_its_original_process(tmp_path,window,request):
    # Require the adapter before spawning so an absent implementation fails
    # immediately and does not become a twenty-second observation timeout.
    from src.runtime.playwright_driver_process import WindowsPipeTransport
    ctx=multiprocessing.get_context("spawn")
    ready=ctx.Event()
    path=tmp_path/"official-driver.json"
    owner=ctx.Process(target=real_driver_worker,args=(str(path),window,ready))
    identities=[]
    owner.start()
    try:
        assert await asyncio.to_thread(ready.wait,20),f"driver window not reached; owner exit={owner.exitcode}"
        identities=[json.loads(path.read_text(encoding="utf-8"))]
        assert live(identities[0])
        owner.terminate()
        await asyncio.to_thread(owner.join,10)
        deadline=asyncio.get_running_loop().time()+10
        while live(identities[0]) and asyncio.get_running_loop().time()<deadline:
            await asyncio.sleep(.05)
        assert not live(identities[0]) and not owner.is_alive() and owner.exitcode!=0
        request.node.user_properties.append(("official_driver",json.dumps(identities)))
    finally:
        if owner.is_alive(): owner.terminate()
        await asyncio.to_thread(owner.join,10)
        if not identities and path.exists(): identities=[json.loads(path.read_text(encoding="utf-8"))]
        await asyncio.to_thread(cleanup,identities)


@pytest.mark.asyncio
async def test_cancelled_start_waits_for_native_driver_cleanup(monkeypatch):
    from playwright._impl._connection import RootChannelOwner
    from src.runtime.playwright_driver_process import WindowsPipeTransport,start_owned_playwright
    entered=asyncio.Event()
    transports=[]
    connect=WindowsPipeTransport.connect
    async def capture(self):
        transports.append(self)
        await connect(self)
    async def pause(self):
        entered.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(WindowsPipeTransport,"connect",capture)
    monkeypatch.setattr(RootChannelOwner,"initialize",pause)
    owner=asyncio.create_task(start_owned_playwright(close_timeout=10))
    try:
        await asyncio.wait_for(entered.wait(),10)
        transport=transports[0]
        identity={"pid":transport._proc.pid,"created_at":psutil.Process(transport._proc.pid).create_time()}
        owner.cancel()
        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(owner,10)
        assert transport.job_scope.closed and transport._native._handle is None and not live(identity)
    finally:
        if not owner.done(): owner.cancel()
        await asyncio.gather(owner,return_exceptions=True)
        for transport in transports: await transport.abort()


@pytest.mark.asyncio
async def test_cancelled_stop_retains_teardown_and_leaves_other_driver_live(monkeypatch):
    import threading
    from src.runtime.playwright_driver_process import start_owned_playwright
    first=await start_owned_playwright(close_timeout=10)
    second=await start_owned_playwright(close_timeout=10)
    transport=first._impl_obj._connection._transport
    entered,resume=threading.Event(),threading.Event()
    original=transport.job_scope.close
    def pause(**kwargs):
        entered.set()
        if not resume.wait(10): raise TimeoutError("controlled close gate expired")
        return original(**kwargs)
    monkeypatch.setattr(transport.job_scope,"close",pause)
    stop=asyncio.create_task(first.stop())
    try:
        assert await asyncio.to_thread(entered.wait,10)
        stop.cancel()
        with pytest.raises(asyncio.CancelledError): await stop
        assert not transport.job_scope.closed
        await protocol_roundtrip(second)
        resume.set()
        await asyncio.wait_for(first.stop(),10)
        assert transport.job_scope.closed and transport._native._handle is None
    finally:
        resume.set()
        await asyncio.gather(first.stop(),second.stop(),return_exceptions=True)


@pytest.mark.asyncio
async def test_driver_write_failure_preserves_cause_and_closes_original_job(monkeypatch,caplog):
    from src.runtime.playwright_driver_process import start_owned_playwright
    driver=await start_owned_playwright(close_timeout=10)
    transport=driver._impl_obj._connection._transport
    def fail(data): raise BrokenPipeError("controlled native write failure")
    monkeypatch.setattr(transport._proc.stdin,"_write_all",fail)
    try:
        with pytest.raises(BrokenPipeError,match="native write failure"):
            await asyncio.wait_for(driver.request.new_context(),10)
        await asyncio.wait_for(transport.wait_until_stopped(),10)
        await asyncio.wait_for(driver.stop(),10)
        assert transport.job_scope.closed and transport._native._handle is None
        assert "browser_driver_pipe_error" in caplog.text
    finally:
        await asyncio.gather(driver.stop(),return_exceptions=True)
        transport.job_scope.close()
        transport._native.close()


@pytest.mark.asyncio
async def test_native_close_failure_cannot_be_reported_as_success(monkeypatch,caplog):
    from src.runtime.playwright_driver_process import start_owned_playwright
    driver=await start_owned_playwright(close_timeout=10)
    transport=driver._impl_obj._connection._transport
    close=transport.job_scope.close
    def fail(**kwargs): raise TimeoutError("controlled Job close timeout")
    monkeypatch.setattr(transport.job_scope,"close",fail)
    try:
        for _ in range(2):
            with pytest.raises(TimeoutError,match="Job close timeout"):
                await asyncio.wait_for(driver.stop(),10)
        assert not transport.job_scope.closed
        assert "browser_driver_stop_failed" in caplog.text
    finally:
        close()
        transport._native.close()


@pytest.mark.asyncio
async def test_initial_read_error_reaches_start_caller_without_hanging(monkeypatch):
    from src.runtime.playwright_driver_process import _PipeReader,WindowsPipeTransport,start_owned_playwright
    transports=[]
    connect=WindowsPipeTransport.connect
    async def capture(self):
        transports.append(self)
        await connect(self)
    async def fail(self,size): raise OSError("controlled native read failure")
    monkeypatch.setattr(WindowsPipeTransport,"connect",capture)
    monkeypatch.setattr(_PipeReader,"readexactly",fail)
    try:
        with pytest.raises(OSError,match="native read failure"):
            await asyncio.wait_for(start_owned_playwright(close_timeout=10),3)
        assert transports[0].job_scope.closed and transports[0]._native._handle is None
    finally:
        for transport in transports: await transport.abort()
