"""One fixed-SDK transport adapter; official Connection and wire protocol stay intact."""
from __future__ import annotations

import asyncio
import logging

from playwright._impl._connection import Connection
from playwright._impl._driver import compute_driver_executable,get_driver_env
from playwright._impl._object_factory import create_remote_object
from playwright._impl._transport import PipeTransport,_get_stderr_fileno
from playwright.async_api._generated import Playwright

from src.runtime.windows_process_scope import WindowsProcessScope

LOGGER=logging.getLogger(__name__)


def _observe(task,event):
    if not task.cancelled() and task.exception() is not None:
        LOGGER.warning(event,extra={"error_type":type(task.exception()).__name__})


class _PipeReader:
    def __init__(self,stream):
        self.stream=stream

    async def readexactly(self,size):
        parts=[]
        remaining=size
        while remaining:
            data=await asyncio.to_thread(self.stream.read,remaining)
            if not data:
                raise asyncio.IncompleteReadError(b"".join(parts),size)
            parts.append(data)
            remaining-=len(data)
        return b"".join(parts)


class _PipeWriter:
    def __init__(self,stream,transport):
        self.stream,self.transport=stream,transport
        self.queue=asyncio.Queue()
        self.closed=False
        self.task=asyncio.create_task(self._pump())
        self.task.add_done_callback(lambda done:_observe(done,"browser_driver_writer_failed"))

    def write(self,data):
        if self.closed:
            raise BrokenPipeError("Browser driver pipe is closed")
        self.queue.put_nowait(data)

    def close(self):
        if not self.closed:
            self.closed=True
            self.queue.put_nowait(None)

    def _write_all(self,data):
        view=memoryview(data)
        while view:
            written=self.stream.write(view)
            if not written:
                raise BrokenPipeError("Browser driver pipe stopped accepting data")
            view=view[written:]

    async def _pump(self):
        try:
            while True:
                data=await self.queue.get()
                if data is None:
                    return
                await asyncio.to_thread(self._write_all,data)
        except OSError as exc:
            LOGGER.log(logging.DEBUG if self.transport._stopped else logging.WARNING,"browser_driver_pipe_error",
                extra={"error_type":type(exc).__name__})
            if not self.transport._stopped and not self.transport.on_error_future.done():
                self.transport.on_error_future.set_exception(exc)
            # EOF is now an expected stop. The official read loop must not
            # replace the already published write failure with a second error.
            self.transport.request_stop()
        finally:
            self.stream.close()


class _PipeProcess:
    def __init__(self,native,transport):
        self.native,self.transport=native,transport
        self.pid=native.pid
        self.stdout=_PipeReader(native.stdout)
        self.stdin=_PipeWriter(native.stdin,transport)
        self._finish_task=None

    async def communicate(self):
        if self._finish_task is None:
            self._finish_task=asyncio.create_task(self._finish())
            self._finish_task.add_done_callback(lambda done:_observe(done,"browser_driver_process_close_failed"))
        await asyncio.shield(self._finish_task)

    async def _finish(self):
        self.stdin.close()
        self.transport.job_scope.terminate()
        await asyncio.to_thread(self.transport.job_scope.close,timeout=self.transport.close_timeout)
        await self.stdin.task
        await asyncio.to_thread(self.native.wait,self.transport.close_timeout)


class WindowsPipeTransport(PipeTransport):
    """Use official framing/run with a creation-contained native pipe process.

    No public upstream counterpart (checked: locked Playwright 1.62.0
    async_api/_context_manager.py and _impl/_transport.py): the public start
    factory has no transport injection. Keep this adapter at that boundary.
    """
    def __init__(self,loop,*,close_timeout,process_scope=None):
        super().__init__(loop)
        self.job_scope=process_scope if process_scope is not None else WindowsProcessScope()
        self.close_timeout=close_timeout
        self._stopped_future=loop.create_future()
        self._proc=None
        self._native=None
        self.on_error_future.add_done_callback(lambda done:_observe(done,"browser_driver_transport_error"))

    async def connect(self):
        try:
            if self._stopped:
                raise RuntimeError("Browser driver transport was stopped before creation")
            executable,entrypoint=compute_driver_executable()
            self._native=self.job_scope.spawn([executable,entrypoint,"run-driver"],env=get_driver_env(),
                stderr_fd=_get_stderr_fileno())
            self._proc=_PipeProcess(self._native,self)
            self._output=self._proc.stdin
        except Exception as exc:
            if not self.on_error_future.done(): self.on_error_future.set_exception(exc)
            if not self._stopped_future.done(): self._stopped_future.set_result(None)
            raise

    def request_stop(self):
        self._stopped=True
        if self._proc is not None:
            self._proc.stdin.close()
        self.job_scope.terminate()

    async def run(self):
        try:
            await super().run()
        except Exception as exc:
            if not self.on_error_future.done():
                self.on_error_future.set_exception(exc)
            self.request_stop()
            raise
        finally:
            if self._proc is not None:
                await self._proc.communicate()
                self._native.close()

    async def abort(self):
        self.request_stop()
        if self._proc is not None:
            await self._proc.communicate()
        else:
            await asyncio.to_thread(self.job_scope.close,timeout=self.close_timeout)
            if self._native is not None: self._native.close()


async def start_owned_playwright(*,close_timeout,process_scope=None):
    """Same official SDK objects; stop observes the complete transport teardown."""
    loop=asyncio.get_running_loop()
    transport=WindowsPipeTransport(loop,close_timeout=close_timeout,process_scope=process_scope)
    connection=Connection(None,create_remote_object,transport,loop)
    async def run_connection():
        try:
            await connection.run()
        finally:
            if connection._init_task is not None:
                connection._init_task.add_done_callback(lambda done:_observe(done,"browser_driver_init_failed"))
    run=asyncio.create_task(run_connection())
    run.add_done_callback(lambda done:_observe(done,"browser_driver_connection_failed"))
    stop_task=None
    async def stop():
        nonlocal stop_task
        if stop_task is None:
            async def finish():
                await connection.stop_async()
                await run
            stop_task=asyncio.create_task(finish())
            stop_task.add_done_callback(lambda done:_observe(done,"browser_driver_stop_failed"))
        await asyncio.shield(stop_task)
    try:
        ready=connection.playwright_future
        done,_=await asyncio.wait({transport.on_error_future,ready},return_when=asyncio.FIRST_COMPLETED)
        if transport.on_error_future in done:
            transport.on_error_future.result()
        driver=Playwright(ready.result())
        driver.stop=stop
        return driver
    except BaseException:
        async def cleanup():
            await transport.abort()
            await asyncio.gather(run,return_exceptions=True)
            # The fixed SDK registers a callback before transport.send. If
            # startup already closed the pipe, send raises before Channel can
            # await that callback; cleanup must still observe its terminal error.
            for callback in connection._callbacks.values():
                callback.future.add_done_callback(lambda done:_observe(done,"browser_driver_start_callback_failed"))
            connection.cleanup()
        task=asyncio.create_task(cleanup())
        task.add_done_callback(lambda done:_observe(done,"browser_driver_start_cleanup_failed"))
        await asyncio.shield(task)
        raise
