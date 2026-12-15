from __future__ import annotations

import asyncio
from contextlib import AsyncExitStack
from dataclasses import asdict
import hashlib
import multiprocessing
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
import psutil
from psycopg import sql

from src.application.context.mcp_runtime_service import MCPRuntimeService
from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.core.config import get_settings
from src.runtime.resource_lease_manager import RedisResourceLeaseManager,ExpiredResourceLease
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.session_resource_store import PostgresSessionResourceStore
from src.application.resources.session_resource_service import SessionResourceService

pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
                              reason="requires real Redis/PostgreSQL and Chromium")


def configured_settings(prefix):
    settings = get_settings().model_copy(deep=True)
    suffix=hashlib.sha256(prefix.encode()).hexdigest()[:12]
    for field,kind in (("postgres_resource_cleanup_table","receipt"),("postgres_browser_allocation_table","allocation"),
        ("postgres_session_resource_table","session"),("postgres_recording_table","recording"),
        ("postgres_recording_event_table","event")):
        setattr(settings.database,field,f"live_browser_{kind}_{suffix}")
    settings.orchestration.resource_browser_host_id="live-browser-"+suffix
    settings.orchestration.browser_headless = True
    settings.orchestration.browser_default_name = "chromium"
    settings.orchestration.resource_default_lease_seconds = 2
    settings.orchestration.redis_task_outbox_streams = prefix + ":cleanup"
    return settings


def make_service(settings, manager, root):
    registry = SimpleNamespace(get=lambda key: SimpleNamespace(
        enabled=True, capabilities=["browser-control"], name="browser"))
    service = MCPRuntimeService(registry, settings)
    service._artifact_root = root
    service.set_resource_lease_manager(manager)
    return service


def context(attempt="a1"):
    return {"session_id": "s-live-browser", "turn_id": "t-live", "context_bundle": {
        "project_id": "p-live-browser", "test_run_id": "r-live-browser",
        "run_item_id": "i-live-browser", "attempt_id": attempt,
    }}


async def command(service, args=None, attempt="a1"):
    return await service.call("browser", "browser-control", {
        "action": "command", "args": args or ["eval", "1"], "raw": True,
    }, context(attempt))


async def wait_until(predicate, timeout=10):
    async def wait():
        while not predicate():
            await asyncio.sleep(.05)
    await asyncio.wait_for(wait(), timeout)


def cleanup_original(harness,task_id):
    with postgres_connect(harness.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT to_jsonb(r) AS original FROM {} r WHERE task_id=%s").format(
            harness.receipts._table),(task_id,))
        return cur.fetchone()["original"]


def recover_browser_cleanup_in_child(prefix, task_id, lease_payload, consume_stream, result_queue):
    from src.core.request_context import bind_request_context

    async def run():
        settings = configured_settings(prefix)
        manager = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix,
                                            cleanup_stream=prefix + ":cleanup")
        await manager.connect()
        try:
            handler = ResourceCleanupTaskHandler(
                PostgresResourceCleanupStore(settings),
                {"browser": BrowserResourceCleanup(
                    settings,
                    allocations=PostgresBrowserAllocationStore(settings),
                    namespace=prefix,
                )},
                manager=manager,
            )
            worker_id = "browser-cleanup-stream-recovery" if consume_stream else "browser-cleanup-process-recovery"
            processed_count = None
            pending_count = None
            if consume_stream:
                queue = RedisTaskQueue(
                    settings.database.redis_url,
                    stream=settings.orchestration.browser_cleanup_task_stream,
                    group="browser-test-cleanup",
                    retention_seconds=0,
                )
                await queue.connect()
                try:
                    worker = RedisTaskWorker.from_settings(
                        queue, settings=settings, consumer=worker_id, handler=handler
                    )
                    processed_count = await worker.run_once()
                    pending_count = len(await queue.pending())
                finally:
                    await queue.close()
                if processed_count != 1:
                    raise AssertionError(f"Expected one original cleanup delivery, processed {processed_count}")
                if pending_count != 0:
                    raise AssertionError(f"Cleanup delivery remained pending after receipt commit: {pending_count}")
            else:
                with bind_request_context(worker_id=worker_id, task_type="resource_cleanup"):
                    await handler.execute(ExpiredResourceLease.from_payload(lease_payload), task_id=task_id)
        finally:
            await manager.close()
        result_queue.put({"pid": os.getpid(), "worker_id": worker_id,
                          "processed_count": processed_count, "pending_count": pending_count})

    asyncio.run(run())


class Harness:
    def __init__(self, settings, prefix, root):
        self.settings, self.prefix, self.root = settings, prefix, root
        self.manager = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix,
                                                cleanup_stream=prefix + ":cleanup")
        self.allocations = PostgresBrowserAllocationStore(settings)
        self.receipts = PostgresResourceCleanupStore(settings)
        self.cleanup = BrowserResourceCleanup(settings, allocations=self.allocations, namespace=prefix)
        self.services = []
        self.unknown_receipts=[]
        self.native_runtimes=[]
        self._owns_tables=False
        self.queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.browser_cleanup_task_stream,
                                    group="browser-test-cleanup",retention_seconds=0)

    def service(self):
        value = make_service(self.settings, self.manager, self.root / str(len(self.services)))
        self.services.append(value)
        return value

    async def initialize(self):
        with postgres_connect(self.settings) as conn,conn.cursor() as cur:
            for table in self._owned_tables():
                cur.execute("SELECT to_regclass(%s) AS relation",(table.as_string(),))
                if cur.fetchone()["relation"] is not None:
                    raise RuntimeError("Live browser fixture relation already exists")
        self._owns_tables=True
        await self.manager.connect()
        await self.manager.configure_quota(scope="resource_type", identifier="browser", limit=1)
        await self.allocations.initialize()
        await self.receipts.initialize()
        await PostgresSessionResourceStore(self.settings).initialize()
        from src.infrastructure.recording_store import PostgresRecordingStore
        await PostgresRecordingStore(self.settings).initialize()
        await self.queue.connect()

    async def cleanup_all(self,*,expect_pending=0):
        await self.manager.reap_expired()
        worker = RedisTaskWorker(self.queue, consumer="browser-test", block_ms=0, batch_size=100,
            reclaim_idle_ms=1,
            handler=ResourceCleanupTaskHandler(self.receipts, {"browser": self.cleanup}, manager=self.manager))
        await worker.run_once()
        pending=await self.queue.pending()
        if expect_pending is not None:
            assert len(pending)==expect_pending
        return pending

    async def close(self):
        # Match the application's AsyncExitStack discipline: assertion or
        # production cleanup failures cannot bypass disposal of owned fixtures.
        async with AsyncExitStack() as cleanup:
            cleanup.push_async_callback(self.manager.close)
            cleanup.push_async_callback(self.queue.close)
            cleanup.push_async_callback(self._delete_owned_keys)
            cleanup.callback(self._drop_owned_tables)
            cleanup.push_async_callback(self._dispose_owned_test_handles)
            if not self._owns_tables:
                return
            if self.unknown_receipts:
                assert await self.manager.usage_snapshot()
                for task_id,lease in self.unknown_receipts:
                    report=await self.receipts.reconcile(task_id,lease,namespace=self.prefix)
                    assert report.status=="unknown"
                    assert not await self.receipts.completed(task_id,allocation_id=lease.allocation_id,
                        lease=lease,namespace=self.prefix)
            else:
                for service in self.services:
                    await service.close()
                await self.cleanup_all()
                assert not await self.manager.usage_snapshot()

    async def _dispose_owned_test_handles(self):
        # Test teardown only, after all business assertions. Do not rewrite a
        # failed/unknown receipt or call this path successful recovery evidence.
        for runtime in [service._playwright_cli for service in self.services]+self.native_runtimes:
            runtime._resource_manager=None
            await runtime.close()

    def _owned_tables(self):
        return (self.receipts._queries,self.receipts._table,self.allocations._table,
            *(sql.Identifier(getattr(self.settings.database,field)) for field in
                ("postgres_recording_event_table","postgres_recording_table","postgres_session_resource_table")))

    def _drop_owned_tables(self):
        if not self._owns_tables:
            return
        with postgres_connect(self.settings) as conn, conn.cursor() as cur:
            for table in self._owned_tables():
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))

    async def _delete_owned_keys(self):
        keys = ([key async for key in self.manager._client.scan_iter(match=self.prefix + ":*")]
            if self.manager._client is not None else [])
        if keys:
            await self.manager._client.delete(*keys)


@pytest_asyncio.fixture
async def harness(tmp_path):
    prefix = "qa:test:browser:" + uuid4().hex
    value = Harness(configured_settings(prefix), prefix, tmp_path)
    try:
        await value.initialize()
        yield value
    finally:
        await value.close()


@pytest.mark.asyncio
async def test_persistent_browser_keeps_redis_capacity_between_commands(harness):
    service = harness.service()
    assert (await command(service))["status"] == "success"
    assert len(service._playwright_cli._sessions) == 1
    assert (await harness.manager.usage_snapshot()).get("resource_type:browser") == 1
    assert (await command(service, ["eval", "2"]))["stdout"].strip() == "2"
    blocked = await command(service, attempt="a2")
    assert blocked == {"status": "waiting_resource", "waiting_reason": "resource_type:browser"}
    assert len(service._playwright_cli._sessions) == 1
    original=next(iter(service._playwright_cli._sessions.values())).allocation
    allocation=(await harness.allocations.get_many([original.allocation_id],namespace=harness.prefix))[original.allocation_id]
    lease=ExpiredResourceLease.from_payload(allocation["lease_record"])
    assert (await command(service, ["close"]))["status"]=="success"
    confirmed=await harness.receipts.completed("task_cleanup_"+lease.lease_token,
        allocation_id=lease.allocation_id,lease=lease,namespace=harness.prefix)
    assert confirmed
    assert not await harness.manager.usage_snapshot()
    await harness.cleanup_all()
    assert not await harness.manager.usage_snapshot()
    assert (await command(service, attempt="a2"))["status"] == "success"


@pytest.mark.asyncio
async def test_idle_browser_renews_lease_and_remote_api_can_close(harness):
    first, other = harness.service(), harness.service()
    assert (await command(first))["status"] == "success"
    scope = first._playwright_session_name(context(), "browser-control-command")
    browser = first._playwright_cli._sessions[scope].browser
    await asyncio.sleep(2.5)
    assert (await harness.manager.list_active())[0]["ttl_ms"] > 0
    assert (await command(other))["status"] == "waiting_resource"
    await other.close_browser_session(scope)
    await wait_until(lambda: not browser.is_connected())
    await harness.cleanup_all()
    assert not await harness.manager.usage_snapshot()


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["lease_lost", "lifetime"])
async def test_active_command_stops_when_ownership_or_lifetime_ends(harness, reason):
    if reason == "lifetime":
        harness.settings.orchestration.resource_browser_max_lifetime_seconds = 2
    service = harness.service()
    await command(service)
    session = next(iter(service._playwright_cli._sessions.values()))
    entered = asyncio.Event()
    await session.page.expose_function("entered", entered.set)
    running = asyncio.create_task(command(service, ["eval", "new Promise(() => { window.entered(); })"]))
    await asyncio.wait_for(entered.wait(), 5)
    if reason == "lease_lost":
        await harness.manager._client.delete(harness.manager._lease_key("browser", session.allocation.lease.resource_id))
    result = await asyncio.wait_for(running, 10)
    assert result["status"] == "waiting_resource"
    assert result["waiting_reason"] == ("browser_lease_lost" if reason == "lease_lost" else "browser_lifetime_expired")
    assert not session.browser.is_connected()


@pytest.mark.asyncio
async def test_startup_binding_failure_closes_real_browser_with_committed_receipt(harness, monkeypatch):
    service = harness.service()
    started = []
    from playwright.async_api import Browser
    original = Browser.new_context

    async def capture(browser, **kwargs):
        started.append(browser)
        return await original(browser, **kwargs)

    async def fail_binding(*args):
        raise RuntimeError("injected durable process binding failure")

    monkeypatch.setattr(Browser, "new_context", capture)
    monkeypatch.setattr(service.browser_resources._allocations, "bind", fail_binding)
    with pytest.raises(RuntimeError, match="injected durable process binding failure"):
        await command(service)
    assert started and not started[0].is_connected()
    assert not await harness.manager.usage_snapshot()
    with postgres_connect(harness.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT status FROM {}").format(harness.receipts._table))
        assert [row["status"] for row in cur.fetchall()]==["completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_name", ["chromium", "firefox"])
async def test_external_cleanup_kills_only_owned_browser(harness, browser_name):
    harness.settings.orchestration.browser_default_name = browser_name
    service = harness.service()
    await command(service)
    session = next(iter(service._playwright_cli._sessions.values()))
    assert session.native_browser_type.name == browser_name
    # Simulate loss of the owner supervisor while its browser remains running.
    session.lease_watch.cancel()
    await session.lease_watch
    unrelated = PythonPlaywrightCliRuntime(harness.settings)
    try:
        assert (await unrelated.run("unrelated", ["eval", "1"], harness.root))["exit_code"] == 0
        other_browser = unrelated._sessions["unrelated"].browser
        await harness.manager.retire(session.allocation.lease)
        assert session.browser.is_connected()
        await harness.cleanup_all()
        assert not session.browser.is_connected()
        assert other_browser.is_connected()
        assert not await harness.manager.usage_snapshot()
    finally:
        await unrelated.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recovery_mode", ["same-process", "spawned-handler", "spawned-stream-consumer"]
)
async def test_browser_cleanup_recovers_closed_scope_after_receipt_commit_loss(
    harness, monkeypatch, recovery_mode
):
    from src.core.request_context import bind_request_context

    service = harness.service()
    assert (await command(service))["status"] == "success"
    session = next(iter(service._playwright_cli._sessions.values()))
    task_id = "task_cleanup_" + session.allocation.lease.lease_token
    cleanup_calls = 0
    cleanup_call = BrowserResourceCleanup.__call__
    finish = PostgresResourceCleanupStore.finish

    async def count_cleanup(adapter, lease):
        nonlocal cleanup_calls
        cleanup_calls += 1
        return await cleanup_call(adapter, lease)

    async def lose_completion_commit(store, current_task_id, *, worker_id, status, error_type=None, lease=None):
        if current_task_id == task_id and status == "completed":
            raise ConnectionError("injected browser cleanup receipt commit loss")
        return await finish(store, current_task_id, worker_id=worker_id, status=status,
            error_type=error_type, lease=lease)

    monkeypatch.setattr(BrowserResourceCleanup, "__call__", count_cleanup)
    monkeypatch.setattr(PostgresResourceCleanupStore, "finish", lose_completion_commit)
    with pytest.raises(ConnectionError, match="browser cleanup receipt commit loss"):
        await service.close_browser_session(session.name, allocation_id=session.allocation.allocation_id)

    assert cleanup_calls == 1
    assert not session.browser.is_connected()
    receipt = cleanup_original(harness, task_id)
    assert receipt["status"] == "running"
    assert receipt["attempts"] == 1
    assert "result_commit" not in receipt["record"]
    allocation = (await harness.allocations.get_many(
        [session.allocation.allocation_id], namespace=harness.prefix))[session.allocation.allocation_id]
    assert allocation["process_scope"]["state"] == "closed"
    lease = ExpiredResourceLease.from_payload(allocation["lease_record"])

    monkeypatch.setattr(PostgresResourceCleanupStore, "finish", finish)
    recovery_identity = None
    if recovery_mode != "same-process":
        spawn = multiprocessing.get_context("spawn")
        result_queue = spawn.Queue()
        recovery_process = spawn.Process(
            target=recover_browser_cleanup_in_child,
            args=(harness.prefix, task_id, asdict(lease), recovery_mode == "spawned-stream-consumer", result_queue),
        )
        try:
            recovery_process.start()
            await asyncio.to_thread(recovery_process.join, 20)
            assert not recovery_process.is_alive(), "independent cleanup recovery worker timed out"
            assert recovery_process.exitcode == 0
            recovery_identity = await asyncio.to_thread(result_queue.get, True, 2)
        finally:
            if recovery_process.is_alive():
                recovery_process.terminate()
                await asyncio.to_thread(recovery_process.join, 10)
            recovery_process.close()
            result_queue.close()
            result_queue.join_thread()
        assert recovery_identity["pid"] != os.getpid()
        expected_worker_id = ("browser-cleanup-stream-recovery" if recovery_mode == "spawned-stream-consumer"
                              else "browser-cleanup-process-recovery")
        assert recovery_identity["worker_id"] == expected_worker_id
        if recovery_mode == "spawned-stream-consumer":
            assert recovery_identity["processed_count"] == 1
            assert recovery_identity["pending_count"] == 0
    else:
        recovery = ResourceCleanupTaskHandler(harness.receipts, {"browser": harness.cleanup}, manager=harness.manager)
        with bind_request_context(worker_id="browser-cleanup-recovery", task_type="resource_cleanup"):
            await recovery.execute(lease, task_id=task_id)

    assert cleanup_calls == 1, "receipt recovery must query the original target, not invoke cleanup again"
    report = await harness.receipts.reconcile(task_id, lease, namespace=harness.prefix)
    assert report.status == "completed" and report.attempts == 1
    completed = cleanup_original(harness, task_id)
    assert completed["worker_id"] == receipt["worker_id"]
    assert completed["record"]["result_commit"]["method"] == "browser_native_scope_absence"
    with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT request,result FROM {} WHERE task_id=%s ORDER BY sequence").format(
            harness.receipts._queries), (task_id,))
        queries = cur.fetchall()
    assert len(queries) == 1
    assert queries[0]["request"]["scope"] == "resource_cleanup_target_query_only"
    assert queries[0]["result"]["status"] == "absent"
    assert queries[0]["result"]["reason_code"] == "processes_absent"
    if recovery_identity is not None:
        assert queries[0]["result"]["absence_observation"]["observer_worker_id"] == recovery_identity["worker_id"]
    assert not await harness.manager.usage_snapshot()


@pytest.mark.asyncio
async def test_browser_process_absence_does_not_complete_open_scope_receipt(harness, monkeypatch):
    from src.core.request_context import bind_request_context
    from src.runtime.task_deferred import TaskDeferred

    service = harness.service()
    assert (await command(service))["status"] == "success"
    session = next(iter(service._playwright_cli._sessions.values()))
    session.lease_watch.cancel()
    await session.lease_watch
    allocation = (await harness.allocations.get_many(
        [session.allocation.allocation_id], namespace=harness.prefix))[session.allocation.allocation_id]
    lease = ExpiredResourceLease.from_payload(allocation["lease_record"])
    task_id = "task_cleanup_" + lease.lease_token
    await harness.manager.retire(lease)

    cleanup_calls = 0
    cleanup_call = BrowserResourceCleanup.__call__
    finish = PostgresResourceCleanupStore.finish

    async def count_cleanup(adapter, observed_lease):
        nonlocal cleanup_calls
        cleanup_calls += 1
        return await cleanup_call(adapter, observed_lease)

    async def lose_completion_commit(store, current_task_id, *, worker_id, status, error_type=None, lease=None):
        if current_task_id == task_id and status == "completed":
            raise ConnectionError("injected browser cleanup receipt commit loss")
        return await finish(store, current_task_id, worker_id=worker_id, status=status,
            error_type=error_type, lease=lease)

    monkeypatch.setattr(BrowserResourceCleanup, "__call__", count_cleanup)
    monkeypatch.setattr(PostgresResourceCleanupStore, "finish", lose_completion_commit)
    first = ResourceCleanupTaskHandler(harness.receipts, {"browser": harness.cleanup}, manager=harness.manager)
    with bind_request_context(worker_id="browser-cleanup-owner", task_type="resource_cleanup"):
        with pytest.raises(ConnectionError, match="browser cleanup receipt commit loss"):
            await first.execute(lease, task_id=task_id)

    assert cleanup_calls == 1
    assert not session.browser.is_connected()
    receipt = cleanup_original(harness, task_id)
    assert receipt["status"] == "running" and receipt["attempts"] == 1
    assert "result_commit" not in receipt["record"]
    allocation = (await harness.allocations.get_many(
        [session.allocation.allocation_id], namespace=harness.prefix))[session.allocation.allocation_id]
    assert allocation["process_scope"]["state"] == "open"

    monkeypatch.setattr(PostgresResourceCleanupStore, "finish", finish)
    recovery = ResourceCleanupTaskHandler(harness.receipts, {"browser": harness.cleanup}, manager=harness.manager)
    with bind_request_context(worker_id="browser-cleanup-observer", task_type="resource_cleanup"):
        with pytest.raises(TaskDeferred, match="cleanup receipt is already running"):
            await recovery.execute(lease, task_id=task_id)

    assert cleanup_calls == 1
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
    report = await harness.receipts.reconcile(task_id, lease, namespace=harness.prefix)
    assert report.status == "unknown" and report.attempts == 1
    with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT request,result FROM {} WHERE task_id=%s ORDER BY sequence").format(
            harness.receipts._queries), (task_id,))
        queries = cur.fetchall()
    assert len(queries) == 1
    assert queries[0]["result"]["status"] == "absent"
    assert queries[0]["result"]["absence_observation"]["scope"] == "browser_bound_process_set_absence_only"
    harness.unknown_receipts.append((task_id, lease))


def child_browser(prefix, root, ready, before_binding):
    from pathlib import Path

    async def run():
        settings = configured_settings(prefix)
        manager = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix,
                                            cleanup_stream=prefix + ":cleanup")
        await manager.connect()
        service = make_service(settings, manager, Path(root))
        if before_binding:
            async def wait_before_binding(*args):
                ready.set()
                await asyncio.Event().wait()
            service.browser_resources._allocations.bind = wait_before_binding
        assert (await command(service))["status"] == "success"
        ready.set()
        await asyncio.Event().wait()
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("before_binding", [False, True])
async def test_killed_worker_recovered_from_durable_browser_intent(harness, before_binding):
    spawn = multiprocessing.get_context("spawn")
    ready = spawn.Event()
    child = spawn.Process(target=child_browser, args=(harness.prefix, str(harness.root), ready, before_binding))
    try:
        child.start()
        assert await asyncio.to_thread(ready.wait, 20)
        owned_processes = psutil.Process(child.pid).children(recursive=True)
        assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
        child.kill()
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive()
        await asyncio.sleep(2.2)
        await harness.cleanup_all()
        assert not await harness.manager.usage_snapshot()
        await wait_until(lambda: all(not process.is_running() or process.status() == psutil.STATUS_ZOMBIE
                                    for process in owned_processes))
        with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT processes FROM {} WHERE lease_namespace = %s").format(
                sql.Identifier(harness.settings.database.postgres_browser_allocation_table)), (harness.prefix,))
            row = cur.fetchone()
            assert bool(row["processes"]) is not before_binding
    finally:
        if child.is_alive():
            child.kill()
            await asyncio.to_thread(child.join, 10)
        child.close()


@pytest.mark.asyncio
async def test_cleanup_failure_keeps_capacity_and_never_blindly_retries(harness, monkeypatch):
    service = harness.service()
    await command(service)
    session=next(iter(service._playwright_cli._sessions.values()))
    session.lease_watch.cancel()
    await session.lease_watch
    allocation=(await harness.allocations.get_many([session.allocation.allocation_id],namespace=harness.prefix))[
        session.allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(allocation["lease_record"])
    task_id="task_cleanup_"+lease.lease_token
    await harness.manager.retire(lease)
    original = harness.cleanup._cleanup_sync

    def fail_cleanup(allocation):
        raise RuntimeError("injected process cleanup failure")

    monkeypatch.setattr(harness.cleanup, "_cleanup_sync", fail_cleanup)
    await harness.cleanup_all()
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
    with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT status FROM {} WHERE record->>'session_id' = %s AND record->>'allocation_id' IN "
                            "(SELECT allocation_id FROM {} WHERE lease_namespace = %s)").format(
            sql.Identifier(harness.settings.database.postgres_resource_cleanup_table),
            sql.Identifier(harness.settings.database.postgres_browser_allocation_table)),
            (context()["session_id"], harness.prefix))
        assert cur.fetchone()["status"] == "failed"
    before=cleanup_original(harness,task_id)
    monkeypatch.setattr(harness.cleanup, "_cleanup_sync", original)
    await asyncio.sleep(1.1)
    harness.unknown_receipts.append((task_id,lease))
    await harness.cleanup_all(expect_pending=1)
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
    assert session.browser.is_connected()
    report=await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)
    assert report.status=="unknown" and report.attempts==1
    assert cleanup_original(harness,task_id)==before
    queries=await harness.receipts.list_target_queries(task_id,lease,namespace=harness.prefix)
    assert len(queries)==1 and queries[0]["result"]["status"]=="present"


@pytest.mark.asyncio
async def test_cleanup_receipt_updates_only_matching_session_allocation(harness):
    store = PostgresSessionResourceStore(harness.settings)
    service = harness.service()
    service._session_resource_service = SessionResourceService(store)
    # Unique session ID ensures this test never touches a real Session resource.
    owner = {**context(), "session_id": "s-browser-projection-" + uuid4().hex}
    try:
        await service.call("browser", "browser-control", {"action": "command", "args": ["eval", "1"]}, owner)
        active = await store.list(owner["session_id"], active_only=True)
        assert len(active) == 1
        assert active[0].metadata["allocation_id"]
        await service.close()
        await harness.cleanup_all()
        assert not await store.list(owner["session_id"], active_only=True)
        assert (await store.list(owner["session_id"]))[0].status.value == "released"
    finally:
        with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE session_id = %s").format(
                sql.Identifier(harness.settings.database.postgres_session_resource_table)), (owner["session_id"],))


@pytest.mark.asyncio
async def test_application_lifespan_wires_native_browser_harness(tmp_path, monkeypatch):
    import httpx
    from redis.asyncio import Redis
    from src import main
    from tests.test_execution_worker_cli import isolated_runtime

    redis_url = os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"]
    async with Redis.from_url(redis_url) as client:
        default_quota = await client.dump("qa:quota:limits")
    app = main.app
    async with isolated_runtime(tmp_path, redis_url=redis_url) as (settings, _, _, _, _):
        container = main.AppContainer()
        container.settings.override(settings)
        with monkeypatch.context() as scoped:
            scoped.setattr(main, "get_settings", lambda: settings)
            scoped.setattr(main, "AppContainer", lambda: container)
            async with app.router.lifespan_context(app):
                mcp = app.state.mcp_runtime_service
                explorer = app.state.tool_runtime_service._ui_exploration_service
                assert mcp.browser_resources is not None
                assert explorer._playwright_runtime._resource_manager is mcp.browser_resources
                from src.schemas.recording import RecordingDriverConfig, RecordingDriverKind
                managed = app.state.recorder_service._registry.create(
                    RecordingDriverConfig(kind=RecordingDriverKind.playwright_managed), recording_id="wiring-check")
                assert managed._runtime._resource_manager is mcp.browser_resources
                assert app.state.resource_lease_manager.namespace == settings.orchestration.resource_lease_namespace
                async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
                    response = await client.get("/api/v1/health")
                    assert response.status_code == 200
                    assert response.json().get("postgres_ok") is True
        assert mcp._playwright_cli._closed
        assert explorer._playwright_runtime._closed
        assert app.state.recorder_service._closed
    async with Redis.from_url(redis_url) as client:
        assert await client.dump("qa:quota:limits") == default_quota
        assert not await client.exists(settings.orchestration.resource_lease_namespace + ":quota:limits")


@pytest.mark.asyncio
async def test_inventory_recovers_browser_when_redis_ownership_is_lost(harness):
    service = harness.service()
    command_result = await command(service)
    assert command_result.get("status") == "success", (
        "browser command must succeed before the test inspects its owned session; "
        f"received status={command_result.get('status')!r}"
    )
    session = next(iter(service._playwright_cli._sessions.values()))
    assert await harness.cleanup.reconcile(harness.manager) == 0
    session.lease_watch.cancel()
    await session.lease_watch
    await harness.manager._client.delete(
        harness.manager._lease_key("browser", session.allocation.lease.resource_id),
        harness.manager._key("lease:registry"), harness.manager._key("lease:metadata"),
        harness.manager._key("quota:usage"),
    )
    assert await harness.cleanup.reconcile(harness.manager) > 0
    await harness.cleanup_all()
    assert not session.browser.is_connected()


@pytest.mark.asyncio
async def test_old_session_cleanup_does_not_close_replacement_browser(harness):
    store = PostgresSessionResourceStore(harness.settings)
    service = harness.service()
    resources = SessionResourceService(store, browser_cleanup=service.close_browser_session)
    service._session_resource_service = resources
    owner = {**context(), "session_id": "s-browser-fence-" + uuid4().hex}
    payload = {"action": "command", "args": ["eval", "1"]}
    try:
        await service.call("browser", "browser-control", payload, owner)
        old = (await resources.list_active(owner["session_id"]))[0]
        await service.close_browser_session(old.resource_key)
        await harness.cleanup_all()
        await service.call("browser", "browser-control", payload, owner)
        replacement = next(iter(service._playwright_cli._sessions.values()))
        assert replacement.allocation.allocation_id != old.metadata["allocation_id"]
        stale_registration = await store.save(old)
        assert stale_registration.metadata["allocation_id"] == replacement.allocation.allocation_id
        await resources._cleanup_one(old, "delayed_old_cleanup")
        assert replacement.browser.is_connected()
        current = await resources.list_active(owner["session_id"])
        assert len(current) == 1
        assert current[0].metadata["allocation_id"] == replacement.allocation.allocation_id
        await service.close_browser_session(old.resource_key)
        await harness.cleanup_all()
        late_registration = await store.save(current[0])
        assert late_registration.status.value == "released"
    finally:
        await service.close()
        await harness.cleanup_all()
        with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE session_id = %s").format(
                sql.Identifier(harness.settings.database.postgres_session_resource_table)), (owner["session_id"],))


@pytest.mark.asyncio
async def test_paused_session_reacquires_browser_resource_in_fresh_runtime(harness):
    """A persisted pause releases the old browser lease; resume may acquire a new one."""
    from src.schemas.session_resource import SessionResourceStatus

    session_id = "s-browser-pause-reacquire-" + uuid4().hex
    owner = {**context(), "session_id": session_id}
    # The fixture defaults to a two-second lease for expiry tests.  Browser
    # startup is an external cold path, so this scenario uses a bounded lease
    # long enough to reach the pause checkpoint before testing reacquisition.
    harness.settings.orchestration.resource_default_lease_seconds = 30
    first = harness.service()
    store = PostgresSessionResourceStore(harness.settings)
    resources = SessionResourceService(store, browser_cleanup=first.close_browser_session)
    first._session_resource_service = resources
    resumed = None
    try:
        initial = await first.call("browser", "browser-control", {
            "action": "command", "args": ["eval", "1"], "raw": True,
        }, owner)
        assert initial["status"] == "success", initial
        released = (await resources.list_active(session_id))[0]
        old_allocation = released.metadata["allocation_id"]
        old_generation = int(released.metadata["allocation_generation"])

        cleaned = await resources.cleanup_session(session_id, reason="session_paused")
        assert len(cleaned) == 1
        assert cleaned[0].status == SessionResourceStatus.released
        assert not await resources.list_active(session_id)

        resumed = harness.service()
        resumed._session_resource_service = resources
        resumed_result = await resumed.call("browser", "browser-control", {
            "action": "command", "args": ["eval", "2"], "raw": True,
        }, owner)
        assert resumed_result["status"] == "success", resumed_result
        active = await resources.list_active(session_id)
        assert len(active) == 1
        assert active[0].status == SessionResourceStatus.active
        assert active[0].metadata["allocation_id"] != old_allocation
        assert int(active[0].metadata["allocation_generation"]) > old_generation
        assert resumed._playwright_cli.session_info(
            resumed._playwright_session_name(owner, "browser-control-command"),
        )["allocation_id"] == active[0].metadata["allocation_id"]
    finally:
        if resumed is not None:
            await resumed.close()
        await first.close()
        await harness.cleanup_all()
        with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE session_id = %s").format(
                sql.Identifier(harness.settings.database.postgres_session_resource_table)), (session_id,))


@pytest.mark.asyncio
async def test_other_host_close_waits_for_owner_queue_receipt(harness, monkeypatch):
    service = harness.service()
    await command(service)
    scope = service._playwright_session_name(context(), "browser-control-command")
    remote_settings = harness.settings.model_copy(deep=True)
    remote_settings.orchestration.resource_browser_host_id = "different-test-host"
    remote = make_service(remote_settings, harness.manager, harness.root / "remote")
    retired = asyncio.Event()
    original = harness.manager.retire

    async def retire(lease):
        result = await original(lease)
        retired.set()
        return result

    monkeypatch.setattr(harness.manager, "retire", retire)
    closing = asyncio.create_task(remote.close_browser_session(scope))
    try:
        await asyncio.wait_for(retired.wait(), 5)
        assert not closing.done()
        assert await harness.manager._client.xlen(remote_settings.orchestration.browser_cleanup_task_stream) == 0
        assert await harness.manager._client.xlen(harness.settings.orchestration.browser_cleanup_task_stream) > 0
        await harness.cleanup_all()
        await asyncio.wait_for(closing, 5)
    finally:
        if not closing.done():
            closing.cancel()
        await asyncio.gather(closing, return_exceptions=True)
        await remote.close()


@pytest_asyncio.fixture
async def recorder(harness):
    from src.application.recorder.recorder_session_service import RecorderSessionService
    from src.application.recorder.drivers import build_default_registry
    from src.infrastructure.recording_store import PostgresRecordingStore

    settings = harness.settings.model_copy(deep=True)
    settings.storage.artifact_root_dir = str(harness.root / "recordings")
    registry = build_default_registry(settings=settings, resource_manager=harness.service().browser_resources)
    create = registry.create
    drivers = []

    def headless_driver(*args, **kwargs):
        driver = create(*args, **kwargs)
        # Only suppress the UI window in tests; retain the real persistent
        # Chromium, driver lifecycle, Redis manager and PostgreSQL stores.
        driver._runtime._settings.orchestration.browser_headless = True
        drivers.append(driver)
        harness.native_runtimes.append(driver._runtime)
        return driver

    registry.create = headless_driver
    store = PostgresRecordingStore(settings)
    await store.initialize()
    service = RecorderSessionService(settings, store, None, registry=registry)
    try:
        yield service, drivers
    finally:
        await service.close()
        await harness.cleanup_all(expect_pending=1 if harness.unknown_receipts else 0)
        for runtime in service._runtimes.values():
            await store.delete_session(runtime.session.id)


def recording_request():
    from src.schemas.recording import RecordingCreateRequest, RecordingDriverConfig, RecordingDriverKind

    return RecordingCreateRequest(project_id="p-recorder-harness-" + uuid4().hex,
        entry_url="about:blank", driver=RecordingDriverConfig(kind=RecordingDriverKind.playwright_managed))


@pytest.mark.asyncio
async def test_managed_recordings_isolate_profiles_and_share_browser_capacity(harness, recorder):
    service, drivers = recorder
    await harness.manager.configure_quota(scope="resource_type", identifier="browser", limit=2)
    first, second = await asyncio.gather(service.launch(recording_request()), service.launch(recording_request()))
    assert len(drivers) == 2
    assert drivers[0]._profile_dir != drivers[1]._profile_dir
    await drivers[0]._context.add_cookies([{"name": "owned", "value": "first", "url": "https://recording.test"}])
    assert not await drivers[1]._context.cookies("https://recording.test")
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 2
    assert (await command(harness.service()))["status"] == "waiting_resource"
    assert {row["session_id"] for row in await harness.manager.list_active()} == {first.id, second.id}
    await service.close()
    assert all(not driver._runtime._sessions for driver in drivers)
    await harness.cleanup_all()
    assert not await harness.manager.usage_snapshot()
    for session in (first, second):
        persisted = await service.get_session(session.id)
        assert persisted.status.value == "failed"
        assert persisted.finalize_metrics["failure_reason"] == "server_shutdown"


@pytest.mark.asyncio
async def test_managed_recording_capacity_returns_conflict_without_browser(harness, recorder):
    from fastapi import FastAPI
    import httpx
    from src.api.routes.recordings import router

    service, drivers = recorder
    await command(harness.service())
    app = FastAPI()
    app.state.recorder_service = service
    app.include_router(router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url="http://test") as client:
        result = await client.post("/api/v1/recordings", json=recording_request().model_dump(mode="json"))
    assert result.status_code == 409
    assert result.json()["detail"] == {"status": "waiting_resource", "waiting_reason": "resource_type:browser"}
    assert all(not driver._runtime._sessions for driver in drivers)
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1


@pytest.mark.asyncio
async def test_managed_recording_navigation_failure_retires_lease(harness, recorder):
    service, drivers = recorder
    request = recording_request()
    request.entry_url = "http://127.0.0.1:1/blocked"
    with pytest.raises(Exception, match="ERR_UNSAFE_PORT"):
        await service.launch(request)
    assert not drivers[0]._runtime._sessions
    assert not await harness.manager.usage_snapshot()
    with postgres_connect(harness.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT status FROM {}").format(harness.receipts._table))
        assert [row["status"] for row in cur.fetchall()]==["completed"]
    await harness.cleanup_all()
    assert not await harness.manager.usage_snapshot()


@pytest.mark.asyncio
async def test_managed_recording_lifetime_expiry_updates_database(harness, recorder):
    service, drivers = recorder
    harness.settings.orchestration.resource_browser_max_lifetime_seconds = 2
    session = await service.launch(recording_request())
    from src.schemas.recording import RecordingStatus
    await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.failed)
    persisted = await service.get_session(session.id)
    assert persisted.finalize_metrics["failure_reason"] == "browser_closed"
    await wait_until(lambda: not drivers[0]._runtime._sessions)
    with postgres_connect(harness.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT * FROM {} WHERE lease_record->>'recording_id' = %s ORDER BY created_at DESC LIMIT 1").format(
            harness.allocations._table),(session.id,))
        allocation=cur.fetchone()
    assert allocation["process_scope"]["state"]=="closed"
    lease=ExpiredResourceLease.from_payload(allocation["lease_record"])
    pending=await harness.cleanup_all(expect_pending=None)
    # The owner-side close may still be finishing the same receipt after the
    # worker iteration returns. Observe the durable PEL after its ACK window
    # before classifying the operation as unknown.
    await asyncio.sleep(.5)
    pending=await harness.queue.pending()
    completed=await harness.receipts.completed("task_cleanup_"+lease.lease_token,
        allocation_id=lease.allocation_id,lease=lease,namespace=harness.prefix)
    if completed:
        # A concurrent observer may leave its delivery pending after the
        # owner committed the same receipt. Durable completion, rather than
        # PEL presence, is the authority; replay only ACKs that delivery.
        if pending:
            await harness.cleanup_all(expect_pending=None)
        assert not await harness.manager.usage_snapshot()
        assert not await harness.queue.pending()
    elif pending:
        harness.unknown_receipts.append(("task_cleanup_"+lease.lease_token,lease))
        assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
        report=await harness.receipts.reconcile("task_cleanup_"+lease.lease_token,lease,namespace=harness.prefix)
        assert report.status=="unknown" and report.attempts==1
    else:
        pytest.fail("cleanup delivery disappeared before durable completion or unknown classification")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["cancel", "shutdown"])
async def test_managed_recording_interrupted_startup_closes_browser(harness, recorder, monkeypatch, stop):
    from playwright.async_api import Page
    from src.schemas.recording import RecordingStatus

    service, drivers = recorder
    navigating = asyncio.Event()

    async def blocked_navigation(*args, **kwargs):
        navigating.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(Page, "goto", blocked_navigation)
    launch = asyncio.create_task(service.launch(recording_request()))
    try:
        await asyncio.wait_for(navigating.wait(), 10)
        assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
        if stop == "cancel":
            launch.cancel()
        else:
            await asyncio.wait_for(service.close(), 10)
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(launch, 10)
        assert not drivers[0]._runtime._sessions
        for runtime in service._runtimes.values():
            assert (await service.get_session(runtime.session.id)).status == RecordingStatus.failed
        await harness.cleanup_all()
        assert not await harness.manager.usage_snapshot()
    finally:
        if not launch.done():
            launch.cancel()
        await asyncio.gather(launch, return_exceptions=True)


def child_recording(prefix, root, project_id, ready, phase):
    from src.application.recorder.drivers import build_default_registry
    from src.application.recorder.recorder_session_service import RecorderSessionService
    from src.infrastructure.recording_store import PostgresRecordingStore
    from src.runtime.browser_resource_manager import BrowserResourceManager
    from src.schemas.recording import RecordingControlAction, RecordingStatus

    async def run():
        if phase == "before_acquire":
            os.environ["ORCHESTRATION__RESOURCE_RECORDING_LAUNCH_TIMEOUT_SECONDS"] = "1"
        settings = configured_settings(prefix)
        settings.storage.artifact_root_dir = root
        manager = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix,
                                            cleanup_stream=prefix + ":cleanup")
        await manager.connect()
        resources = BrowserResourceManager(settings, lease_manager=manager)
        registry = build_default_registry(settings=settings, resource_manager=resources)
        create = registry.create

        def headless(*args, **kwargs):
            driver = create(*args, **kwargs)
            driver._runtime._settings.orchestration.browser_headless = True
            return driver

        registry.create = headless
        store = PostgresRecordingStore(settings)
        await store.initialize()
        service = RecorderSessionService(settings, store, None, registry=registry)

        async def suspend(*args, **kwargs):
            ready.set()
            await asyncio.Event().wait()

        if phase == "before_binding":
            resources._allocations.bind = suspend
        elif phase == "before_redis_binding":
            manager.prepare_allocation = suspend
        elif phase == "before_acquire":
            resources.acquire = suspend
        request = recording_request()
        request.project_id = project_id
        session = await service.launch(request)
        await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.ready)
        await service.control(session.id, RecordingControlAction.start)
        ready.set()
        await asyncio.Event().wait()

    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["active", "before_binding", "before_redis_binding", "before_acquire"])
async def test_killed_recorder_recovers_business_state_and_rejects_late_update(harness, phase):
    from src.infrastructure.recording_store import PostgresRecordingStore
    from src.schemas.recording import RecordingStatus

    store = PostgresRecordingStore(harness.settings)
    await store.initialize()
    project_id = "p-recorder-kill-" + uuid4().hex
    spawn = multiprocessing.get_context("spawn")
    ready = spawn.Event()
    child = spawn.Process(target=child_recording,
        args=(harness.prefix, str(harness.root), project_id, ready, phase))
    try:
        child.start()
        assert await asyncio.to_thread(ready.wait, 20)
        sessions = await store.list_sessions(project_id=project_id)
        assert len(sessions) == 1
        session = sessions[0]
        assert session.status.value == ("active" if phase == "active" else "launching")
        owned_processes = psutil.Process(child.pid).children(recursive=True)
        child.kill()
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive()
        await asyncio.sleep(2.2)
        await harness.cleanup.reconcile(harness.manager)
        await harness.cleanup_all()
        recovered = await store.get_session(session.id)
        assert recovered.status == RecordingStatus.failed
        assert recovered.ended_at is not None
        assert recovered.finalize_metrics["failure_reason"] == (
            "browser_launch_expired" if phase == "before_acquire" else "browser_resource_recovered")
        assert bool(recovered.metadata.get("browser_allocation_id")) is (phase != "before_acquire")
        assert not await harness.manager.usage_snapshot()
        await wait_until(lambda: all(not p.is_running() or p.status() == psutil.STATUS_ZOMBIE for p in owned_processes))
        stale = await store.update_status(session.id, RecordingStatus.active)
        assert stale.status == RecordingStatus.failed
        assert stale.finalize_metrics == recovered.finalize_metrics
    finally:
        if child.is_alive():
            child.kill()
            await asyncio.to_thread(child.join, 10)
        child.close()
        for session in await store.list_sessions(project_id=project_id):
            await store.delete_session(session.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "discarded"])
async def test_recording_cleanup_preserves_terminal_result(harness, recorder, terminal):
    from src.schemas.recording import RecordingStatus

    service, drivers = recorder
    session = await service.launch(recording_request())
    await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.ready)
    expected = await service._update(service._runtimes[session.id], RecordingStatus(terminal),
                                     finalize_metrics={"verified_result": terminal})
    await drivers[0].close()
    await harness.cleanup_all()
    result = await service._store.update_status(session.id, RecordingStatus.active,
                                                finalize_metrics={"late": True})
    assert result.status == expected.status
    assert result.finalize_metrics == expected.finalize_metrics
    assert result.ended_at == expected.ended_at


@pytest.mark.asyncio
async def test_recording_recovery_commit_failure_repairs_projection_and_resolves_closed_scope(harness, recorder, monkeypatch):
    from src.schemas.recording import RecordingStatus

    service, drivers = recorder
    session = await service.launch(recording_request())
    await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.ready)
    runtime = service._runtimes[session.id]
    await service._cancel_task(runtime.closed_task)
    allocation=next(iter(drivers[0]._runtime._sessions.values())).allocation
    row=(await harness.allocations.get_many([allocation.allocation_id],namespace=harness.prefix))[allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(row["lease_record"])
    task_id="task_cleanup_"+lease.lease_token
    with monkeypatch.context() as patch:
        async def fail_projection(*args):
            raise RuntimeError("injected recording recovery database failure")
        patch.setattr(PostgresBrowserAllocationStore,"mark_session_released",fail_projection)
        with pytest.raises(RuntimeError,match="recovery database failure"):
            await drivers[0].close()
    assert (await service.get_session(session.id)).status == RecordingStatus.ready
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
    before=cleanup_original(harness,task_id)
    recording_before=await service.get_session(session.id)
    assert (await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)).status=="unknown"
    await harness.cleanup_all(expect_pending=0)
    recovered = await service.get_session(session.id)
    assert recovered.status == RecordingStatus.failed
    assert recovered.finalize_metrics["failure_reason"]=="browser_resource_recovered"
    assert recovered != recording_before
    receipt_after=cleanup_original(harness,task_id)
    assert receipt_after["status"]=="failed" and receipt_after==before
    assert (await harness.manager.usage_snapshot()).get("resource_type:browser",0)==0
    report=await harness.receipts.reconcile(task_id,lease,namespace=harness.prefix)
    assert report.status=="observed_absent" and report.attempts==1
    queries=await harness.receipts.list_target_queries(task_id,lease,namespace=harness.prefix)
    assert len(queries)==1 and queries[0]["result"]["status"]=="absent"


@pytest.mark.asyncio
async def test_recording_inventory_cursor_passes_live_intents(harness):
    from src.core.request_context import bind_request_context
    from src.infrastructure.recording_store import PostgresRecordingStore
    from src.schemas.recording import RecordingSession, RecordingDriverKind
    from src.runtime.browser_resource_manager import BrowserResourceManager

    settings = harness.settings
    settings.orchestration.resource_browser_reconcile_batch_size = 1
    settings.orchestration.resource_default_lease_seconds = 30
    await harness.manager.configure_quota(scope="resource_type", identifier="browser", limit=3)
    store = PostgresRecordingStore(settings)
    await store.initialize()
    resources = BrowserResourceManager(settings, lease_manager=harness.manager)
    sessions, allocations = [], []
    try:
        for index in range(3):
            session = RecordingSession(project_id="p-cursor-" + uuid4().hex, entry_url="about:blank",
                driver_kind=RecordingDriverKind.playwright_managed, metadata=resources.recording_launch_metadata())
            sessions.append(await store.create_session(session))
            with bind_request_context(project_id=session.project_id, session_id=session.id):
                allocations.append(await resources.acquire("recording:" + session.id, recording_id=session.id))
        await resources.retire(allocations[-1].lease)
        assert [await harness.cleanup.reconcile(harness.manager) for _ in range(3)] == [0, 0, 1]
        await harness.cleanup_all()
        assert (await store.get_session(sessions[-1].id)).status.value == "failed"
        assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 2
    finally:
        for allocation in allocations:
            await resources.retire(allocation.lease)
        await harness.cleanup_all()
        for session in sessions:
            await store.delete_session(session.id)


@pytest.mark.asyncio
async def test_inflight_recording_control_cannot_overwrite_recovery(harness, recorder, monkeypatch):
    from src.schemas.recording import RecordingControlAction, RecordingStatus

    service, drivers = recorder
    session = await service.launch(recording_request())
    await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.ready)
    runtime = service._runtimes[session.id]
    await service._cancel_task(runtime.closed_task)
    original = drivers[0].set_capture_enabled
    changed, proceed = asyncio.Event(), asyncio.Event()

    async def delayed_control(enabled):
        await original(enabled)
        changed.set()
        await proceed.wait()

    monkeypatch.setattr(drivers[0], "set_capture_enabled", delayed_control)
    control = asyncio.create_task(service.control(session.id, RecordingControlAction.start))
    try:
        await asyncio.wait_for(changed.wait(), 5)
        allocation = next(iter(drivers[0]._runtime._sessions.values())).allocation
        await harness.manager.retire(allocation.lease)
        await harness.cleanup_all()
        proceed.set()
        with pytest.raises(ValueError, match="already failed"):
            await asyncio.wait_for(control, 5)
        assert service.runtime_status(session.id) == RecordingStatus.failed
        assert runtime.consume_task is None
        assert (await service.get_session(session.id)).finalize_metrics["failure_reason"] == "browser_resource_recovered"
    finally:
        proceed.set()
        await asyncio.gather(control, return_exceptions=True)


@pytest.mark.asyncio
async def test_recording_binding_rejects_deadline_elapsed_while_waiting_for_lock(harness):
    from src.infrastructure.recording_store import PostgresRecordingStore
    from src.schemas.recording import RecordingSession, RecordingDriverKind
    from src.runtime.browser_resource_manager import BrowserResourceManager

    settings = harness.settings
    settings.orchestration.resource_recording_launch_timeout_seconds = 2
    store = PostgresRecordingStore(settings)
    resources = BrowserResourceManager(settings, lease_manager=harness.manager)
    session = await store.create_session(RecordingSession(project_id="p-lock-" + uuid4().hex,
        entry_url="about:blank", driver_kind=RecordingDriverKind.playwright_managed,
        metadata=resources.recording_launch_metadata()))
    lease = await harness.manager.acquire(resource_type="browser", resource_id="browser:" + session.id,
        worker_id="late-launch", session_id=session.id, project_id=session.project_id, lease_seconds=30)
    allocation_id = uuid4().hex
    preparing = None
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT id FROM {} WHERE id = %s FOR UPDATE").format(
                sql.Identifier(settings.database.postgres_recording_table)), (session.id,))
            cur.execute("SELECT pg_backend_pid() AS pid")
            locker_pid = cur.fetchone()["pid"]
            preparing = asyncio.create_task(harness.allocations.prepare(allocation_id, lease,
                namespace=harness.prefix, host_id=settings.orchestration.resource_browser_host_id,
                session_name="recording:" + session.id, recording_id=session.id))

            def binding_is_waiting():
                with postgres_connect(settings) as probe, probe.cursor() as pc:
                    pc.execute("SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE %s = ANY(pg_blocking_pids(pid))) AS blocked",
                               (locker_pid,))
                    return pc.fetchone()["blocked"]

            await wait_until(binding_is_waiting)

            def deadline_has_elapsed():
                cur.execute(sql.SQL("SELECT launch_expires_at <= clock_timestamp() AS expired FROM {} WHERE id = %s").format(
                    sql.Identifier(settings.database.postgres_recording_table)), (session.id,))
                return cur.fetchone()["expired"]

            await wait_until(deadline_has_elapsed)
        with pytest.raises(ValueError, match="expired"):
            await asyncio.wait_for(asyncio.shield(preparing), 5)
        assert not await harness.allocations.get_many([allocation_id], namespace=harness.prefix)
        assert "browser_allocation_id" not in (await store.get_session(session.id)).metadata
        assert await store.recover_unbound_launches(namespace=harness.prefix,
            host_id=settings.orchestration.resource_browser_host_id, limit=10) == 1
    finally:
        if preparing is not None:
            await asyncio.gather(preparing, return_exceptions=True)
        await resources.retire(lease)
        await harness.cleanup_all()
        await store.delete_session(session.id)


@pytest.mark.asyncio
async def test_unbound_recovery_is_scoped_bounded_and_skips_locked_rows(harness):
    from src.infrastructure.recording_store import PostgresRecordingStore
    from src.schemas.recording import RecordingSession, RecordingDriverKind
    from src.runtime.browser_resource_manager import BrowserResourceManager

    settings = harness.settings
    store = PostgresRecordingStore(settings)
    resources = BrowserResourceManager(settings, lease_manager=harness.manager)
    owner = resources.recording_launch_metadata()
    table = sql.Identifier(settings.database.postgres_recording_table)
    sessions = []
    try:
        for metadata in (owner, owner, owner, {**owner, "browser_host_id": "other-host"},
                         {**owner, "browser_lease_namespace": harness.prefix + ":other"}, {}):
            sessions.append(await store.create_session(RecordingSession(project_id="p-scope-" + uuid4().hex,
                entry_url="about:blank", driver_kind=RecordingDriverKind.playwright_managed, metadata=metadata)))
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET launch_expires_at = clock_timestamp() - INTERVAL '1 second' WHERE id = ANY(%s)").format(table),
                ([session.id for index, session in enumerate(sessions) if index != 2],))

        async def recover():
            return await store.recover_unbound_launches(namespace=harness.prefix,
                host_id=settings.orchestration.resource_browser_host_id, limit=1)

        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT id FROM {} WHERE id = %s FOR UPDATE").format(table), (sessions[0].id,))
            results = await asyncio.wait_for(asyncio.gather(recover(), recover()), 5)
            assert sum(results) == 1
            assert (await store.get_session(sessions[0].id)).status.value == "launching"
        assert await recover() == 1
        assert await recover() == 0
        for session in sessions[:2]:
            persisted = await store.get_session(session.id)
            assert persisted.status.value == "failed"
            assert persisted.finalize_metrics["failure_reason"] == "browser_launch_expired"
        for session in sessions[2:]:
            assert (await store.get_session(session.id)).status.value == "launching"
    finally:
        for session in sessions:
            await store.delete_session(session.id)


@pytest.mark.asyncio
async def test_bound_recording_ignores_launch_deadline_and_client_ownership(harness, recorder):
    from src.schemas.recording import RecordingStatus

    service, drivers = recorder
    request = recording_request()
    request.metadata = {"browser_allocation_id": "forged", "browser_host_id": "other-host",
                        "browser_lease_namespace": "other-namespace", "label": "preserved"}
    session = await service.launch(request)
    await wait_until(lambda: service.runtime_status(session.id) == RecordingStatus.ready)
    allocation = next(iter(drivers[0]._runtime._sessions.values())).allocation
    persisted = await service.get_session(session.id)
    assert persisted.metadata == {
        "browser_allocation_id": allocation.allocation_id,
        "browser_host_id": harness.settings.orchestration.resource_browser_host_id,
        "browser_lease_namespace": harness.prefix, "label": "preserved",
        "finish_settings": {"scope_key":"internal_default","revision":0,"payload":{"timeout_seconds":30.0}},
    }
    with postgres_connect(harness.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET launch_expires_at = clock_timestamp() - INTERVAL '1 second' WHERE id = %s").format(
            sql.Identifier(harness.settings.database.postgres_recording_table)), (session.id,))
    assert await harness.cleanup.reconcile(harness.manager) == 0
    assert (await service.get_session(session.id)).status == RecordingStatus.ready
    assert await drivers[0]._page.evaluate("1 + 1") == 2
    assert (await harness.manager.usage_snapshot())["resource_type:browser"] == 1
