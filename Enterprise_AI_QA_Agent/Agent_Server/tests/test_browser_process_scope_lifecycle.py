"""Native closure is durable before any Session/recording projection succeeds."""
import os
import sys
import asyncio
import json
import multiprocessing
from pathlib import Path

import pytest

from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.resource_lease_manager import ExpiredResourceLease
from test_live_browser_leases import harness,recorder,recording_request,wait_until,command

pytestmark=[pytest.mark.skipif(sys.platform!="win32",reason="requires native Windows Job"),
    pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS")!="1",reason="requires Chromium/PostgreSQL/Redis")]


@pytest.mark.asyncio
async def test_scope_intent_precedes_real_driver_and_closure_survives_projection_failure(harness,monkeypatch):
    service=harness.service()
    runtime=service._playwright_cli
    start=runtime._start_playwright
    observed=[]
    async def capture(**kwargs):
        session=next(iter(runtime._sessions.values()))
        row=(await harness.allocations.get_many([session.allocation.allocation_id],namespace=harness.prefix))[
            session.allocation.allocation_id]
        fact=row.get("process_scope")
        assert fact is not None,"native driver creation has no durable scope intent"
        assert fact["state"]=="open" and row["processes"]==[]
        assert fact["scope"]["scope_id"]==kwargs["process_scope"].scope_id
        assert kwargs["process_scope"].spawned_roots==0
        observed.append(fact)
        return await start(**kwargs)
    monkeypatch.setattr(runtime,"_start_playwright",capture)
    result=await command(service)
    assert result["status"]=="success",result.get("stderr")
    session=next(iter(runtime._sessions.values()))
    row=(await harness.allocations.get_many([session.allocation.allocation_id],namespace=harness.prefix))[
        session.allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(row["lease_record"])
    harness.unknown_receipts.append(("task_cleanup_"+lease.lease_token,lease))
    async def fail(*args): raise RuntimeError("controlled projection failure after native close")
    with monkeypatch.context() as patch:
        patch.setattr(PostgresBrowserAllocationStore,"mark_session_released",fail)
        with pytest.raises(RuntimeError,match="projection failure"):
            await runtime.close_session(session.name)
    after=(await harness.allocations.get_many([row["allocation_id"]],namespace=harness.prefix))[row["allocation_id"]]
    fact=after.get("process_scope")
    assert fact is not None and fact["state"]=="closed"
    assert fact["scope"]==observed[0]["scope"]
    assert fact["closure"]["scope_id"]==fact["scope"]["scope_id"]
    assert fact["closure"]["spawned_roots"]==1 and fact["closure"]["active_processes"]==0
    assert fact["closure"]["closed_at"]
    assert after["processes"]==row["processes"]
    assert (await harness.manager.usage_snapshot())["resource_type:browser"]==1


@pytest.mark.asyncio
async def test_cancelled_scope_registration_settles_before_closed_proof(harness,monkeypatch):
    from unittest.mock import AsyncMock
    from test_live_browser_leases import context
    service=harness.service()
    runtime=service._playwright_cli
    register=service.browser_resources._allocations.register_process_scope
    entered,resume=asyncio.Event(),asyncio.Event()
    async def hold(*args,**kwargs):
        result=await register(*args,**kwargs)
        entered.set()
        await resume.wait()
        return result
    monkeypatch.setattr(service.browser_resources._allocations,"register_process_scope",hold)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("cancelled scope registration sent driver"))
    owner=asyncio.create_task(command(service))
    try:
        await asyncio.wait_for(entered.wait(),10)
        owner.cancel()
        for _ in range(5): await asyncio.sleep(0)
        assert not owner.done()
        resume.set()
        with pytest.raises(asyncio.CancelledError): await asyncio.wait_for(owner,10)
        name=service._playwright_session_name(context(),"browser-control-command")
        row=await harness.allocations.get_for_scope(name,namespace=harness.prefix)
        assert row["process_scope"]["state"]=="closed"
        assert row["process_scope"]["closure"]["spawned_roots"]==0
        runtime._start_playwright.assert_not_awaited()
        assert not runtime._sessions and not await harness.manager.usage_snapshot()
    finally:
        resume.set()
        await asyncio.gather(owner,return_exceptions=True)


def native_scope_worker(prefix,root,path,phase,ready):
    from test_live_browser_leases import configured_settings,make_service
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from test_windows_chromium_process_scope import browser_snapshot
    async def run():
        settings=configured_settings(prefix)
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=prefix,cleanup_stream=prefix+":cleanup")
        await manager.connect()
        service=make_service(settings,manager,Path(root))
        await command(service)
        runtime=service._playwright_cli
        session=next(iter(runtime._sessions.values()))
        Path(path).write_text(json.dumps(dict(allocation_id=session.allocation.allocation_id,
            processes=browser_snapshot(session))),encoding="utf-8")
        close=service.browser_resources._allocations.close_process_scope
        async def hold(*args,**kwargs):
            if phase=="after": await close(*args,**kwargs)
            ready.set()
            await asyncio.Event().wait()
        service.browser_resources._allocations.close_process_scope=hold
        await runtime.close_session(session.name)
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase",["before","after"])
async def test_killed_native_scope_writer_keeps_only_its_committed_fact(harness,tmp_path,phase,request):
    from test_windows_browser_process_scope import live,cleanup
    ctx=multiprocessing.get_context("spawn")
    ready=ctx.Event()
    path=tmp_path/"native-scope-window.json"
    owner=ctx.Process(target=native_scope_worker,args=(harness.prefix,str(tmp_path/"worker"),str(path),phase,ready))
    identities=[]
    owner.start()
    try:
        assert await asyncio.to_thread(ready.wait,25),f"scope close window absent; worker exit={owner.exitcode}"
        metadata=json.loads(path.read_text(encoding="utf-8"))
        identities=metadata["processes"]
        row=(await harness.allocations.get_many([metadata["allocation_id"]],namespace=harness.prefix))[metadata["allocation_id"]]
        assert row["process_scope"]["state"]==("open" if phase=="before" else "closed")
        assert all(not live(identity) for identity in identities)
        lease=ExpiredResourceLease.from_payload(row["lease_record"])
        task_id="task_cleanup_"+lease.lease_token
        if phase=="before":
            harness.unknown_receipts.append((task_id,lease))
        from test_live_browser_leases import cleanup_original
        original=cleanup_original(harness,task_id)
        assert original["status"]=="running"
        owner.terminate()
        await asyncio.to_thread(owner.join,10)
        assert not owner.is_alive() and owner.exitcode!=0
        await harness.cleanup_all(expect_pending=1 if phase=="before" else 0)
        after=(await harness.allocations.get_many([row["allocation_id"]],namespace=harness.prefix))[row["allocation_id"]]
        assert after==row
        receipt=cleanup_original(harness,task_id)
        if phase=="before":
            assert receipt==original and (await harness.manager.usage_snapshot())["resource_type:browser"]==1
            assert (await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)).status=="unknown"
        else:
            assert receipt["status"]=="completed" and receipt["record"]["result_commit"]["method"]=="browser_native_scope_absence"
            assert not await harness.manager.usage_snapshot()
        queries=await harness.receipts.list_target_queries(task_id,lease,namespace=harness.prefix)
        assert len(queries)==1 and queries[0]["result"]["status"]=="absent"
        request.node.user_properties.append(("browser_tree",json.dumps(identities)))
    finally:
        if owner.is_alive(): owner.terminate()
        await asyncio.to_thread(owner.join,10)
        if not identities and path.exists(): identities=json.loads(path.read_text(encoding="utf-8"))["processes"]
        await asyncio.to_thread(cleanup,identities)


@pytest.mark.asyncio
async def test_recording_unknown_keeps_business_original_but_retains_closed_scope(harness,recorder,monkeypatch):
    from src.schemas.recording import RecordingStatus
    service,drivers=recorder
    session=await service.launch(recording_request())
    await wait_until(lambda: service.runtime_status(session.id)==RecordingStatus.ready)
    await service._cancel_task(service._runtimes[session.id].closed_task)
    allocation=next(iter(drivers[0]._runtime._sessions.values())).allocation
    row=(await harness.allocations.get_many([allocation.allocation_id],namespace=harness.prefix))[allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(row["lease_record"])
    original=await service.get_session(session.id)
    async def fail(*args): raise RuntimeError("controlled recording projection failure")
    with monkeypatch.context() as patch:
        patch.setattr(PostgresBrowserAllocationStore,"mark_session_released",fail)
        with pytest.raises(RuntimeError,match="projection failure"):
            await drivers[0].close()
    after=(await harness.allocations.get_many([allocation.allocation_id],namespace=harness.prefix))[allocation.allocation_id]
    fact=after.get("process_scope")
    assert fact is not None and fact["state"]=="closed","closed native scope was discarded before projection"
    assert await service.get_session(session.id)==original
    report=await harness.receipts.reconcile("task_cleanup_"+lease.lease_token,lease,namespace=harness.prefix)
    assert report.status=="unknown" and report.attempts==1


@pytest.mark.asyncio
async def test_scope_registration_ack_loss_closes_original_before_any_driver(harness,monkeypatch):
    from unittest.mock import AsyncMock
    from test_live_browser_leases import context
    service=harness.service()
    runtime=service._playwright_cli
    register=service.browser_resources._allocations.register_process_scope
    async def lose_ack(*args,**kwargs):
        await register(*args,**kwargs)
        raise ConnectionError("controlled native scope registration ACK loss")
    monkeypatch.setattr(service.browser_resources._allocations,"register_process_scope",lose_ack)
    runtime._start_playwright=AsyncMock(side_effect=AssertionError("unknown registration dispatched driver"))
    with pytest.raises(RuntimeError,match="registration ACK loss"):
        await command(service)
    name=service._playwright_session_name(context(),"browser-control-command")
    row=await harness.allocations.get_for_scope(name,namespace=harness.prefix)
    assert row["process_scope"]["state"]=="closed"
    assert row["process_scope"]["closure"]["spawned_roots"]==0
    runtime._start_playwright.assert_not_awaited()
    assert not runtime._sessions and not await harness.manager.usage_snapshot()


@pytest.mark.asyncio
async def test_native_closure_commit_ack_loss_recovers_from_closed_scope_without_replaying_cleanup(harness,monkeypatch):
    service=harness.service()
    runtime=service._playwright_cli
    await command(service)
    session=next(iter(runtime._sessions.values()))
    row=(await harness.allocations.get_many([session.allocation.allocation_id],namespace=harness.prefix))[
        session.allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(row["lease_record"])
    task_id="task_cleanup_"+lease.lease_token
    from src.runtime.session_resource_store import PostgresSessionResourceStore
    from src.schemas.session_resource import SessionResourceKind,SessionResourceRecord
    session_store=PostgresSessionResourceStore(harness.settings)
    await session_store.save(SessionResourceRecord(session_id=lease.session_id,kind=SessionResourceKind.browser_session,
        resource_key=row["session_name"],metadata={"allocation_id":lease.allocation_id,
            "allocation_generation":row["generation"]}))
    close=service.browser_resources._allocations.close_process_scope
    async def lose_ack(*args,**kwargs):
        await close(*args,**kwargs)
        raise ConnectionError("controlled native closure ACK loss")
    monkeypatch.setattr(service.browser_resources._allocations,"close_process_scope",lose_ack)
    with pytest.raises(ConnectionError,match="closure ACK loss"):
        await runtime.close_session(session.name)
    after=(await harness.allocations.get_many([row["allocation_id"]],namespace=harness.prefix))[row["allocation_id"]]
    assert after["process_scope"]["state"]=="closed"
    assert session.process_scope.closed and runtime._sessions[session.name] is session
    assert session.process_scope.closure()==after["process_scope"]["closure"]
    assert (await harness.manager.usage_snapshot())["resource_type:browser"]==1
    receipt_before=harness.receipts._read_sync(task_id)
    assert receipt_before["status"]=="failed"
    assert (await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)).status=="unknown"
    def forbidden_cleanup(*args,**kwargs):
        raise AssertionError("closed-scope recovery must not redispatch browser cleanup")
    harness.cleanup._cleanup_sync=forbidden_cleanup
    await harness.cleanup_all(expect_pending=0)
    receipt_after=harness.receipts._read_sync(task_id)
    assert receipt_after==receipt_before
    assert (await harness.manager.usage_snapshot()).get("resource_type:browser",0)==0
    report=await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)
    assert report.status=="observed_absent" and report.attempts==receipt_before["attempts"]
    queries=await harness.receipts.list_target_queries(task_id,lease,namespace=harness.prefix)
    assert len(queries)==1 and queries[0]["result"]["status"]=="absent"
    session_resources=await session_store.list(lease.session_id,active_only=False)
    assert len(session_resources)==1 and session_resources[0].status.value=="released"
