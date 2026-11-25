from __future__ import annotations

import asyncio
import signal

import pytest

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
