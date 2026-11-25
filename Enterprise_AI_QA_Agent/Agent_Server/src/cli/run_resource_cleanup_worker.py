"""Run the lease registry cleanup process independently from the API."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import platform
import re
import signal

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.core.request_context import new_id
from src.application.docker_management_service import DockerManagementService
from src.runtime.docker_resource_cleanup import DockerResourceCleanup
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.session_resource_store import PostgresSessionResourceStore
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.recording_store import PostgresRecordingStore
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.runtime.resource_cleanup_worker import (
    ResourceCleanupTaskHandler,
    ResourceCleanupWorker,
)
from src.runtime.resource_lease_manager import RedisResourceLeaseManager

LOGGER = logging.getLogger(__name__)


def _default_worker_id() -> str:
    host = re.sub(r"[^A-Za-z0-9_.-]", "_", platform.node() or "host")
    suffix = new_id("p").split("_", 1)[1][:8]
    return f"cleanup_{host}_{os.getpid()}_{suffix}"


def build_cleanup_callbacks(settings, *, manager=None, allocations=None, browser_allocations=None):
    return {"docker": DockerResourceCleanup(settings, allocations=allocations,
        namespace=manager.namespace if manager is not None else "qa", docker=DockerManagementService(settings)),
        "browser": BrowserResourceCleanup(settings, allocations=browser_allocations,
            namespace=manager.namespace if manager is not None else "qa")}


async def _run_workers(reaper, cleanup_worker, browser_cleanup_worker) -> None:
    loop = asyncio.get_running_loop()
    shutdown_requested = asyncio.Event()
    received_signal: int | None = None

    # No in-project counterpart (checked: src/cli worker entrypoints): bridge
    # SIGTERM to cooperative stops so in-flight cleanup receipts can finish.
    def request_shutdown(signum, _frame) -> None:
        nonlocal received_signal
        received_signal = signum
        loop.call_soon_threadsafe(shutdown_requested.set)

    workers = (reaper, cleanup_worker, browser_cleanup_worker)
    previous_handler = signal.signal(signal.SIGTERM, request_shutdown)
    try:
        async with asyncio.TaskGroup() as group:
            for worker in workers:
                group.create_task(worker.run())
            await shutdown_requested.wait()
            LOGGER.info("resource_cleanup_shutdown_requested", extra={
                "signal_number": received_signal,
            })
            for worker in workers:
                worker.stop()
    finally:
        signal.signal(signal.SIGTERM, previous_handler)


async def _run(*, once: bool, worker_id: str) -> None:
    settings = get_settings()
    manager = RedisResourceLeaseManager(
        settings.database.redis_url,
        socket_timeout_seconds=settings.orchestration.redis_task_socket_timeout_seconds,
        cleanup_stream=settings.orchestration.cleanup_task_stream,
        key_prefix=settings.orchestration.resource_lease_namespace,
    )
    queue = RedisTaskQueue(
        settings.database.redis_url,
        stream=settings.orchestration.cleanup_task_stream,
        group=f"{settings.orchestration.redis_task_consumer_group}:cleanup",
        socket_timeout_seconds=settings.orchestration.redis_task_socket_timeout_seconds,
        retention_seconds=settings.orchestration.redis_task_retention_seconds,
        retention_interval_seconds=settings.orchestration.redis_task_retention_interval_seconds,
        retention_batch_size=settings.orchestration.redis_task_retention_batch_size,
    )
    store = PostgresResourceCleanupStore(settings)
    allocations = PostgresResourceAllocationStore(settings)
    browser_allocations = PostgresBrowserAllocationStore(settings)
    callbacks = build_cleanup_callbacks(settings, manager=manager, allocations=allocations, browser_allocations=browser_allocations)
    browser_queue = RedisTaskQueue(settings.database.redis_url,
        stream=settings.orchestration.browser_cleanup_task_stream,
        group=f"{settings.orchestration.redis_task_consumer_group}:browser-cleanup",
        socket_timeout_seconds=settings.orchestration.redis_task_socket_timeout_seconds,
        retention_seconds=settings.orchestration.redis_task_retention_seconds,
        retention_interval_seconds=settings.orchestration.redis_task_retention_interval_seconds,
        retention_batch_size=settings.orchestration.redis_task_retention_batch_size)
    reaper = ResourceCleanupWorker(
        manager,
        interval_seconds=settings.orchestration.resource_cleanup_interval_seconds,
        reconcilers=callbacks.values(),
        worker_id=worker_id,
    )
    cleanup_worker = RedisTaskWorker.from_settings(
        queue,
        settings=settings,
        consumer=worker_id,
        handler=ResourceCleanupTaskHandler(store, callbacks, manager=manager),
    )
    browser_cleanup_worker = RedisTaskWorker.from_settings(browser_queue, settings=settings,
        consumer=worker_id, handler=ResourceCleanupTaskHandler(store, callbacks, manager=manager))
    try:
        await store.initialize()
        await allocations.initialize()
        await browser_allocations.initialize()
        await PostgresSessionResourceStore(settings).initialize()
        await PostgresRecordingStore(settings).initialize()
        await manager.connect()
        await queue.connect()
        await browser_queue.connect()
        if once:
            count = await reaper.run_once()
            cleaned = await cleanup_worker.run_once()
            cleaned += await browser_cleanup_worker.run_once()
            print(f"resource_cleanup_reaped={count}")
            print(f"resource_cleanup_completed={cleaned}")
        else:
            await _run_workers(reaper, cleanup_worker, browser_cleanup_worker)
    finally:
        reaper.stop()
        cleanup_worker.stop()
        browser_cleanup_worker.stop()
        await queue.close()
        await browser_queue.close()
        await manager.close()


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(description="Reap expired Redis resource leases independently from API workers.")
    parser.add_argument("--once", action="store_true", help="Run one bounded sweep and exit")
    parser.add_argument("--worker-id", default=None, help="Stable unique cleanup consumer id")
    args = parser.parse_args()
    try:
        asyncio.run(_run(once=args.once, worker_id=args.worker_id or _default_worker_id()))
    except KeyboardInterrupt:
        return
    except Exception as exc:
        print(f"resource_cleanup_failed error_type={type(exc).__name__}")
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
