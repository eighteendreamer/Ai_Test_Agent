"""Installed Chromium on local blank pages; native Job and process identities."""
import asyncio
import json
import multiprocessing
import os
from pathlib import Path
import sys

import psutil
import pytest

from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from test_live_browser_lifecycle import browser_settings
from test_windows_browser_process_scope import live,cleanup

pytestmark=[
    pytest.mark.skipif(sys.platform!="win32",reason="requires Windows Job Objects"),
    pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS")!="1",reason="requires installed Chromium"),
]


def browser_snapshot(session):
    import win32api
    import win32con
    import win32job
    transport=session.playwright._impl_obj._connection._transport
    driver=psutil.Process(transport._proc.pid)
    processes=[driver,*driver.children(recursive=True)]
    records=[]
    for process in processes:
        try:
            identity=dict(pid=process.pid,created_at=process.create_time(),name=process.name())
            handle=win32api.OpenProcess(win32con.PROCESS_QUERY_INFORMATION|win32con.SYNCHRONIZE,False,process.pid)
            try:
                assert win32job.IsProcessInJob(handle,transport.job_scope._job),identity
            finally:
                handle.Close()
            records.append(identity)
        except psutil.NoSuchProcess:
            continue  # A short-lived descendant already exited before observation.
    assert any("chrome" in record["name"].lower() for record in records)
    assert len(records)>=2
    return records


def browser_owner(path,root,ready):
    async def run():
        runtime=PythonPlaywrightCliRuntime(browser_settings())
        try:
            session=await runtime.open_context("owned",Path(root),url="about:blank",open_args=[])
            assert await session.page.evaluate("1+1")==2
            Path(path).write_text(json.dumps(browser_snapshot(session)),encoding="utf-8")
            ready.set()
            await asyncio.Event().wait()
        finally:
            await runtime.close()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_owner_kill_reaps_real_chromium_and_driver_in_original_job(tmp_path,request):
    ctx=multiprocessing.get_context("spawn")
    ready=ctx.Event()
    path=tmp_path/"chromium-identities.json"
    owner=ctx.Process(target=browser_owner,args=(str(path),str(tmp_path/"owned"),ready))
    identities=[]
    owner.start()
    try:
        assert await asyncio.to_thread(ready.wait,25),f"Chromium never ready; owner exit={owner.exitcode}"
        identities=json.loads(path.read_text(encoding="utf-8"))
        assert all(live(item) for item in identities)
        owner.terminate()
        await asyncio.to_thread(owner.join,10)
        deadline=asyncio.get_running_loop().time()+10
        while any(live(item) for item in identities) and asyncio.get_running_loop().time()<deadline:
            await asyncio.sleep(.05)
        assert not owner.is_alive() and owner.exitcode!=0
        assert not any(live(item) for item in identities)
        request.node.user_properties.append(("browser_tree",json.dumps(identities)))
    finally:
        if owner.is_alive(): owner.terminate()
        await asyncio.to_thread(owner.join,10)
        if not identities and path.exists(): identities=json.loads(path.read_text(encoding="utf-8"))
        await asyncio.to_thread(cleanup,identities)


@pytest.mark.asyncio
async def test_failed_context_and_browser_close_still_reap_native_job(tmp_path,monkeypatch,caplog,request):
    from playwright._impl._errors import TargetClosedError
    runtime=PythonPlaywrightCliRuntime(browser_settings())
    identities=[]
    try:
        session=await runtime.open_context("owned",tmp_path,url="about:blank",open_args=[])
        identities=browser_snapshot(session)
        async def fail_context(): raise RuntimeError("controlled context close failure")
        async def fail_browser(): raise RuntimeError("controlled browser close failure")
        with monkeypatch.context() as patch:
            patch.setattr(session.context,"close",fail_context)
            patch.setattr(session.browser,"close",fail_browser)
            with pytest.raises(RuntimeError,match="context close failure"):
                await runtime.close_session("owned")
        transport=session.playwright._impl_obj._connection._transport
        assert transport.job_scope.closed and transport._native._handle is None
        assert all(not live(item) for item in identities)
        assert runtime._sessions["owned"] is session
        assert "browser_cleanup_phase_failed" in caplog.text and "browser_session_cleanup_failed" in caplog.text
        request.node.user_properties.append(("browser_tree",json.dumps(identities)))
        # Locked _browser_context.close latches closing before its channel
        # send. The first real retry sees the already stopped connection and
        # must remain visible; the subsequent SDK call is then idempotent.
        with pytest.raises(TargetClosedError,match="closed"):
            await runtime.close()
        assert runtime._sessions["owned"] is session
    finally:
        await runtime.close()
        await asyncio.to_thread(cleanup,identities)
    assert not runtime._sessions
