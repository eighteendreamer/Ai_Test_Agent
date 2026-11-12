"""Every explicit native close command uses the shared cleanup decision."""
from types import SimpleNamespace

import pytest

from test_browser_cleanup_query import browser_query,browser_inventory,originals
from test_browser_close_receipt import close_manager,mcp_service
from test_python_playwright_lifecycle import ControlledRuntime
from src.runtime.resource_lease_manager import ResourceUnavailable


@pytest.mark.asyncio
@pytest.mark.parametrize("verb",["close","delete-data","close-all","kill-all"])
@pytest.mark.parametrize("status",["running","failed"])
async def test_native_close_commands_cannot_bypass_original_receipt(browser_inventory,tmp_path,verb,status):
    h=browser_inventory
    scope=h.lease.resource_id
    runtime=ControlledRuntime()
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,generation=1,lease=h.lease)
    runtime._resource_manager=close_manager(h)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original-cleanup",namespace=h.prefix)
    if status=="failed":
        await h.store.finish(task_id,worker_id="original-cleanup",status="failed",error_type="ConnectionError",lease=h.lease)
    before=originals(h)
    try:
        with pytest.raises(ResourceUnavailable):
            await runtime.run(scope,["--raw",verb],tmp_path)
        session.context.close.assert_not_awaited()
        session.browser.close.assert_not_awaited()
        session.playwright.stop.assert_not_awaited()
        assert originals(h)==before and h.process.poll() is None and runtime._sessions[scope] is session
        assert tmp_path.exists() and (await h.manager.usage_snapshot())["global:all"]==1
    finally:
        runtime._resource_manager=None
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verb",["close","delete-data","close-all","kill-all"])
async def test_native_close_commands_commit_original_receipt_without_lock_recursion(browser_inventory,tmp_path,verb):
    h=browser_inventory
    scope=h.lease.resource_id
    runtime=ControlledRuntime()
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,generation=1,lease=h.lease)
    runtime._resource_manager=close_manager(h)
    try:
        result=await runtime.run(scope,[verb],tmp_path)
        assert result["exit_code"]==0 and not result["timed_out"]
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.prefix)
        assert report.status=="completed" and report.attempts==1
        assert h.process.poll() is not None and not await h.manager.usage_snapshot()
        session.context.close.assert_awaited_once()
        session.browser.close.assert_awaited_once()
        session.playwright.stop.assert_awaited_once()
        assert not runtime._sessions
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_one_shot_mcp_finally_cannot_close_an_unknown_operation(browser_inventory,tmp_path):
    h=browser_inventory
    await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="original",namespace=h.prefix)
    calls=[]
    async def close(scope,**kwargs): calls.append(scope)
    service=mcp_service(h,close)
    before=originals(h)
    with pytest.raises(ResourceUnavailable):
        await service._close_playwright_session(h.lease.resource_id,tmp_path)
    assert not calls and originals(h)==before and h.process.poll() is None


@pytest.mark.asyncio
async def test_native_close_error_preserves_cli_result_shape_and_no_second_disposal(browser_inventory,tmp_path,caplog):
    h=browser_inventory
    scope=h.lease.resource_id
    runtime=ControlledRuntime()
    await runtime.run(scope,["noop"],tmp_path)
    session=runtime._sessions[scope]
    session.allocation=SimpleNamespace(allocation_id=h.allocation_id,generation=1,lease=h.lease)
    runtime._resource_manager=close_manager(h)
    session.context.close.side_effect=ConnectionError("private-cli-close-diagnostic")
    try:
        result=await runtime.run(scope,["close"],tmp_path)
        assert result["exit_code"]==1 and not result["timed_out"] and "ConnectionError" in result["stderr"]
        assert set(result)=={"command","exit_code","stdout","stderr","timed_out","artifacts"}
        before=originals(h)
        assert before["receipt"][0]["record"]["status"]=="failed"
        with pytest.raises(ResourceUnavailable):
            await runtime.run(scope,["close"],tmp_path)
        session.context.close.assert_awaited_once()
        session.browser.close.assert_awaited_once()
        session.playwright.stop.assert_awaited_once()
        assert h.process.poll() is None and originals(h)==before
        assert "private-cli-close-diagnostic" not in caplog.text
    finally:
        session.context.close.side_effect=None
        runtime._resource_manager=None
        await runtime.close()
