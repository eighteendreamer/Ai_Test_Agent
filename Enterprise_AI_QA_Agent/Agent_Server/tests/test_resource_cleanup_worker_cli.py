from __future__ import annotations

import asyncio
import signal
import subprocess
import sys
import textwrap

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
