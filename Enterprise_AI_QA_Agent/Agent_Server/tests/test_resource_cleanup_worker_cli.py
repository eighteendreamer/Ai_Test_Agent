from __future__ import annotations

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
from uuid import uuid4

import pytest
from redis import Redis

from src.core.config import get_settings
from src.cli.run_resource_cleanup_worker import _run_workers


class _StopAwareWorker:
    def __init__(self) -> None:
        self.started = asyncio.Event()
        self.stopped = asyncio.Event()
        self.stop_calls = 0

    async def run(self) -> None:
        self.started.set()
        await self.stopped.wait()

    def stop(self) -> None:
        self.stop_calls += 1
        self.stopped.set()


@pytest.mark.asyncio
async def test_sigterm_stops_all_cleanup_workers_and_restores_previous_handler():
    previous_handler = signal.getsignal(signal.SIGTERM)
    workers = [_StopAwareWorker(), _StopAwareWorker(), _StopAwareWorker()]
    runner = asyncio.create_task(_run_workers(*workers))
    try:
        await asyncio.wait_for(
            asyncio.gather(*(worker.started.wait() for worker in workers)), timeout=1
        )
        installed_handler = signal.getsignal(signal.SIGTERM)
        assert callable(installed_handler)
        assert installed_handler is not previous_handler
        signal.raise_signal(signal.SIGTERM)
        await asyncio.wait_for(runner, timeout=1)

        assert [worker.stop_calls for worker in workers] == [1, 1, 1]
        assert all(worker.stopped.is_set() for worker in workers)
        assert signal.getsignal(signal.SIGTERM) is previous_handler
    finally:
        if not runner.done():
            installed_handler = signal.getsignal(signal.SIGTERM)
            if installed_handler is not previous_handler:
                signal.raise_signal(signal.SIGTERM)
            if not runner.done():
                runner.cancel()
            await asyncio.gather(runner, return_exceptions=True)


def test_sigterm_stops_cleanup_workers_in_an_independent_process():
    script = textwrap.dedent(
        """
        import asyncio
        import signal

        from src.cli.run_resource_cleanup_worker import _run_workers

        class Worker:
            def __init__(self, send_signal=False):
                self.send_signal = send_signal
                self.stopped = asyncio.Event()
                self.stop_calls = 0

            async def run(self):
                if self.send_signal:
                    await asyncio.sleep(0)
                    signal.raise_signal(signal.SIGTERM)
                await self.stopped.wait()

            def stop(self):
                self.stop_calls += 1
                self.stopped.set()

        async def main():
            previous_handler = signal.getsignal(signal.SIGTERM)
            workers = [Worker(send_signal=True), Worker(), Worker()]
            await _run_workers(*workers)
            assert [worker.stop_calls for worker in workers] == [1, 1, 1]
            assert all(worker.stopped.is_set() for worker in workers)
            assert signal.getsignal(signal.SIGTERM) is previous_handler

        asyncio.run(main())
        """
    )
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", script],
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, (
        f"SIGTERM subprocess exited {result.returncode}; "
        f"stdout={result.stdout!r}; stderr={result.stderr!r}"
    )


@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_POSTGRES_TESTS") != "1"
    or os.environ.get("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires the isolated PostgreSQL and Redis test services",
)
def test_cleanup_cli_main_stops_in_an_independent_process_on_sigterm():
    from tests.isolated_live_services import assert_isolated_settings

    settings = get_settings()
    assert_isolated_settings(settings)
    namespace = f"qa:test:cleanup-cli:{uuid4().hex}"
    environment = os.environ.copy()
    environment.update({
        "ORCHESTRATION__RESOURCE_LEASE_NAMESPACE": namespace,
        "ORCHESTRATION__REDIS_TASK_OUTBOX_STREAMS": f"{namespace}:cleanup",
    })
    script = textwrap.dedent(
        """
        import os
        import signal
        import threading
        import time

        from src.application.docker_management_service import DockerManagementService
        from src.core.config import get_settings
        from tests.isolated_live_services import assert_isolated_settings
        from src.runtime.redis_task_worker import RedisTaskWorker
        from src.runtime.resource_cleanup_worker import ResourceCleanupWorker
        import src.runtime.browser_resource_cleanup as browser_cleanup

        settings = get_settings()
        assert_isolated_settings(settings)
        namespace = os.environ["ORCHESTRATION__RESOURCE_LEASE_NAMESPACE"]
        assert settings.orchestration.resource_lease_namespace == namespace
        assert settings.orchestration.cleanup_task_stream == f"{namespace}:cleanup"

        async def no_docker_containers(self):
            return []

        DockerManagementService.list_containers = no_docker_containers
        browser_cleanup.browser_processes = lambda **_kwargs: []

        started_count = [0]
        started_lock = threading.Lock()
        workers_started = threading.Event()

        def mark_worker_started():
            with started_lock:
                started_count[0] += 1
                if started_count[0] == 3:
                    workers_started.set()

        original_reaper_run = ResourceCleanupWorker.run
        original_task_worker_run = RedisTaskWorker.run

        async def observed_reaper_run(self):
            mark_worker_started()
            await original_reaper_run(self)

        async def observed_task_worker_run(self):
            mark_worker_started()
            await original_task_worker_run(self)

        ResourceCleanupWorker.run = observed_reaper_run
        RedisTaskWorker.run = observed_task_worker_run

        from src.cli import run_resource_cleanup_worker as cli

        previous_handler = signal.getsignal(signal.SIGTERM)
        signal_ready = threading.Event()

        def send_sigterm_after_handler_installation():
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if (signal.getsignal(signal.SIGTERM) is not previous_handler
                        and workers_started.is_set()):
                    signal_ready.set()
                    signal.raise_signal(signal.SIGTERM)
                    return
                time.sleep(0.01)

        sender = threading.Thread(
            target=send_sigterm_after_handler_installation,
            name="cleanup-cli-sigterm-sender",
            daemon=True,
        )
        sender.start()
        cli.main()
        sender.join(timeout=2)
        assert signal_ready.is_set()
        assert not sender.is_alive()
        print("cleanup_cli_main_returned", flush=True)
        """
    )
    client = Redis.from_url(settings.database.redis_url, decode_responses=True)
    try:
        assert not list(client.scan_iter(match=f"{namespace}:*"))
        result = subprocess.run(
            [sys.executable, "-X", "utf8", "-c", script],
            check=False,
            capture_output=True,
            text=True,
            timeout=30,
            env=environment,
        )
        assert result.returncode == 0, (
            f"cleanup CLI exited {result.returncode}; "
            f"stdout={result.stdout!r}; stderr={result.stderr!r}"
        )
        process_output = result.stdout + result.stderr
        assert "resource_cleanup_shutdown_requested" in process_output
        assert "cleanup_cli_main_returned" in result.stdout
    finally:
        keys = list(client.scan_iter(match=f"{namespace}:*"))
        if keys:
            client.delete(*keys)
        assert not list(client.scan_iter(match=f"{namespace}:*"))
        client.close()
