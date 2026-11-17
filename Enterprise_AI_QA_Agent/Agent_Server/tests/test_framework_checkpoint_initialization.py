"""A cancelled initializer still owns its real pool until work and cleanup settle."""
import asyncio
import json
import logging
import threading
from types import SimpleNamespace

from langgraph.checkpoint.base import empty_checkpoint
from psycopg_pool import ConnectionPool
import pytest

from src.application.deep_agents.threaded_postgres_saver import ThreadedPostgresSaver
from src.core.log_format import ContextFormatter
from tests.test_framework_checkpoint_fencing import harness, checkpoint_harness, config, start


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["open", "setup"])
@pytest.mark.parametrize("cancel_twice", [False, True])
async def test_initialization_cancellation_settles_before_pool_disposal(
        checkpoint_harness, monkeypatch, phase, cancel_twice):
    h = checkpoint_harness
    await start(h)
    gate = SimpleNamespace(entered=threading.Event(), release=threading.Event(),
        finished=threading.Event(), pool=None, early_close=False, error=None)
    original_open, original_close = ConnectionPool.open, ConnectionPool.close
    original_setup = ThreadedPostgresSaver.setup

    def block(callback):
        gate.entered.set()
        try:
            assert gate.release.wait(10), "Initializer gate was not released"
            callback()
        except Exception as exc:
            gate.error = exc
            raise
        finally:
            gate.finished.set()

    def opening(pool, *args, **kwargs):
        gate.pool = pool
        if phase == "open":
            block(lambda: original_open(pool, *args, **kwargs))
        else:
            original_open(pool, *args, **kwargs)

    def setup(saver):
        if phase == "setup":
            block(lambda: original_setup(saver))
        else:
            original_setup(saver)

    def closing(pool, *args, **kwargs):
        if pool is gate.pool and not gate.finished.is_set():
            gate.early_close = True
        original_close(pool, *args, **kwargs)

    monkeypatch.setattr(ConnectionPool, "open", opening)
    monkeypatch.setattr(ConnectionPool, "close", closing)
    monkeypatch.setattr(ThreadedPostgresSaver, "setup", setup)

    async def acquire():
        async with h.provider.open(owner=h.owner.runtime_owner):
            pytest.fail("A cancelled initializer yielded a saver")

    task = asyncio.create_task(acquire())
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        task.cancel("first controlled initializer cancellation")
        await asyncio.sleep(.05)
        abandoned = task.done()
        if cancel_twice:
            task.cancel("second controlled initializer cancellation")
            await asyncio.sleep(.05)
            abandoned |= task.done()
        gate.release.set()
        assert await asyncio.to_thread(gate.finished.wait, 5)
        with pytest.raises(asyncio.CancelledError, match="first controlled initializer cancellation"):
            await task
        assert not gate.early_close, "Pool disposal raced its running initializer"
        assert not abandoned, "Initialization cancellation abandoned its thread"
        assert gate.error is None and gate.pool.closed
        assert h.provider._pool is None and h.provider._saver is None
        assert not h.provider._initialized
        monkeypatch.setattr(ConnectionPool, "open", original_open)
        monkeypatch.setattr(ConnectionPool, "close", original_close)
        monkeypatch.setattr(ThreadedPostgresSaver, "setup", original_setup)
        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            assert h.provider._pool is not gate.pool
            saved = await saver.aput(config(h), empty_checkpoint(), {}, {})
            assert (await saver.aget_tuple(saved)).config == saved
    finally:
        gate.release.set()
        await asyncio.to_thread(gate.finished.wait, 5)
        await asyncio.gather(task, return_exceptions=True)
        if gate.pool is not None:
            await asyncio.to_thread(original_close, gate.pool)


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["open", "setup"])
@pytest.mark.parametrize("cancel_initially", [False, True])
@pytest.mark.parametrize("close_fails", [False, True])
async def test_cleanup_cancellation_keeps_initial_failure_and_owns_retry_handle(
        checkpoint_harness, monkeypatch, caplog, phase, cancel_initially, close_fails):
    h = checkpoint_harness
    await start(h)
    gate = SimpleNamespace(entered=threading.Event(), release=threading.Event(),
        initialized=threading.Event(), continue_initialization=threading.Event(), pool=None)
    failure = RuntimeError("private initializer error")
    close_failure = OSError("private cleanup error")
    original_open, original_close = ConnectionPool.open, ConnectionPool.close
    original_setup = ThreadedPostgresSaver.setup

    def fail_initialization():
        gate.initialized.set()
        if cancel_initially:
            assert gate.continue_initialization.wait(10), "Initialization failure gate was not released"
        raise failure

    def opening(pool, *args, **kwargs):
        gate.pool = pool
        original_open(pool, *args, **kwargs)
        if phase == "open":
            fail_initialization()

    def setup(saver):
        original_setup(saver)
        if phase == "setup":
            fail_initialization()

    def closing(pool, *args, **kwargs):
        gate.entered.set()
        assert gate.release.wait(10), "Initialization cleanup gate was not released"
        if close_fails:
            raise close_failure
        original_close(pool, *args, **kwargs)

    monkeypatch.setattr(ConnectionPool, "open", opening)
    monkeypatch.setattr(ConnectionPool, "close", closing)
    monkeypatch.setattr(ThreadedPostgresSaver, "setup", setup)
    caplog.set_level(logging.INFO, logger="src.application.deep_agents.checkpoint_provider")

    async def acquire():
        async with h.provider.open(owner=h.owner.runtime_owner):
            pytest.fail("A failed initializer yielded a saver")

    task = asyncio.create_task(acquire())
    try:
        assert await asyncio.to_thread(gate.initialized.wait, 5)
        if cancel_initially:
            task.cancel("first controlled failed initialization cancellation")
        gate.continue_initialization.set()
        assert await asyncio.to_thread(gate.entered.wait, 5)
        task.cancel("first cleanup cancellation")
        await asyncio.sleep(.05)
        task.cancel("second cleanup cancellation")
        await asyncio.sleep(.05)
        abandoned = task.done()
        gate.release.set()
        expected = asyncio.CancelledError if cancel_initially else RuntimeError
        with pytest.raises(expected) as caught:
            await task
        if cancel_initially:
            assert caught.value.args == ("first controlled failed initialization cancellation",)
        else:
            assert caught.value is failure
        assert not abandoned, "Initialization failure abandoned its cleanup thread"
        assert not h.provider._initialized
        if close_fails:
            assert h.provider._pool is gate.pool and h.provider._saver is not None
            assert not gate.pool.closed
        else:
            assert h.provider._pool is None and h.provider._saver is None
            assert gate.pool.closed
        records = [r for r in caplog.records if r.message == "deep_agent_checkpoint_initialization_failed"]
        assert len(records) == 1
        assert records[0].error_type == ("CancelledError" if cancel_initially else "RuntimeError")
        rendered = ContextFormatter("%(message)s").format(records[0])
        assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
            "error_type": records[0].error_type, "schema": h.settings.deep_agents.checkpoint_schema}
        event = "deep_agent_checkpoint_close_failed" if close_fails else "deep_agent_checkpoint_closed"
        closed, = [r for r in caplog.records if r.message == event]
        diagnostics = {"schema": h.settings.deep_agents.checkpoint_schema, "cancellation_count": 2}
        if close_fails:
            diagnostics["error_type"] = "OSError"
        assert json.loads(ContextFormatter("%(message)s").format(closed).split(" diagnostics=", 1)[1]) == diagnostics
        assert str(failure) not in caplog.text and str(close_failure) not in caplog.text
        monkeypatch.setattr(ConnectionPool, "open", original_open)
        monkeypatch.setattr(ConnectionPool, "close", original_close)
        monkeypatch.setattr(ThreadedPostgresSaver, "setup", original_setup)
        await h.provider.close()
        assert gate.pool.closed and h.provider._pool is None
        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            assert h.provider._pool is not gate.pool
            saved = await saver.aput(config(h), empty_checkpoint(), {}, {})
            assert (await saver.aget_tuple(saved)).config == saved
    finally:
        gate.continue_initialization.set()
        gate.release.set()
        await asyncio.gather(task, return_exceptions=True)
        if gate.pool is not None:
            await asyncio.to_thread(original_close, gate.pool)
