"""Closing a real pool must settle before cancellation releases its handle."""
import asyncio
import logging
import threading
from types import SimpleNamespace

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from tests.test_framework_checkpoint_fencing import harness, checkpoint_harness, config, start


def block_close(pool, monkeypatch, *, failure=None):
    gate = SimpleNamespace(entered=threading.Event(), release=threading.Event(),
        finished=threading.Event(), calls=0, original=pool.close)

    def blocked_close():
        gate.calls += 1
        gate.entered.set()
        try:
            assert gate.release.wait(10), "The owned close gate was not released"
            if failure is not None:
                raise failure
            gate.original()
        finally:
            gate.finished.set()

    monkeypatch.setattr(pool, "close", blocked_close)
    return gate


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_twice", [False, True])
async def test_cancelled_pool_close_drains_and_reopens_original_checkpoint(
        checkpoint_harness, monkeypatch, cancel_twice):
    h = checkpoint_harness
    await start(h)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        saved = await saver.aput(config(h), empty_checkpoint(), {}, {})
        before = await saver.aget_tuple(saved)
    pool = h.provider._pool
    gate = block_close(pool, monkeypatch)
    closing = asyncio.create_task(h.provider.close())
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        closing.cancel("first controlled close cancellation")
        await asyncio.sleep(.05)
        abandoned = closing.done()
        if cancel_twice:
            closing.cancel("second controlled close cancellation")
            await asyncio.sleep(.05)
            abandoned |= closing.done()
        gate.release.set()
        assert await asyncio.to_thread(gate.finished.wait, 5)
        with pytest.raises(asyncio.CancelledError, match="first controlled close cancellation"):
            await closing
        assert pool.closed
        assert h.provider._pool is None and h.provider._saver is None and not h.provider._initialized
        assert not abandoned, "close() abandoned the still-running pool shutdown thread"
        async with h.provider.open(owner=h.owner.runtime_owner) as reopened:
            assert h.provider._pool is not pool
            assert await reopened.aget_tuple(saved) == before
    finally:
        gate.release.set()
        await asyncio.to_thread(gate.finished.wait, 5)
        await asyncio.gather(closing, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_close_serializes_duplicate_shutdown_and_reopen(checkpoint_harness, monkeypatch, cancel):
    h = checkpoint_harness
    await start(h)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        saved = await saver.aput(config(h), empty_checkpoint(), {}, {})
        before = await saver.aget_tuple(saved)
    pool = h.provider._pool
    gate = block_close(pool, monkeypatch)

    async def reopen():
        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            return h.provider._pool, await saver.aget_tuple(saved)

    closing = asyncio.create_task(h.provider.close())
    duplicate = opening = None
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        duplicate = asyncio.create_task(h.provider.close())
        await asyncio.sleep(.05)
        opening = asyncio.create_task(reopen())
        if cancel:
            closing.cancel("controlled serialization cancellation")
        await asyncio.sleep(.05)
        assert not closing.done() and not duplicate.done() and not opening.done()
        assert gate.calls == 1
        gate.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError, match="controlled serialization cancellation"):
                await closing
        else:
            await closing
        await duplicate
        new_pool, after = await opening
        assert pool.closed and new_pool is not pool and not new_pool.closed
        assert gate.calls == 1 and after == before
    finally:
        gate.release.set()
        await asyncio.gather(*(task for task in (closing, duplicate, opening) if task is not None),
            return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_failed_close_is_visible_and_can_be_retried(checkpoint_harness, monkeypatch, caplog, cancel):
    h = checkpoint_harness
    await start(h)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        saved = await saver.aput(config(h), empty_checkpoint(), {}, {})
        before = await saver.aget_tuple(saved)
    pool, original_saver = h.provider._pool, h.provider._saver
    failure = RuntimeError("private injected close diagnostic")
    gate = block_close(pool, monkeypatch, failure=failure)
    caplog.set_level(logging.INFO, logger="src.application.deep_agents.checkpoint_provider")
    closing = asyncio.create_task(h.provider.close())
    try:
        assert await asyncio.to_thread(gate.entered.wait, 5)
        if cancel:
            closing.cancel("first controlled failed close cancellation")
            await asyncio.sleep(.05)
            closing.cancel("second controlled failed close cancellation")
            await asyncio.sleep(.05)
            assert not closing.done()
        gate.release.set()
        if cancel:
            with pytest.raises(asyncio.CancelledError, match="first controlled failed close cancellation"):
                await closing
        else:
            with pytest.raises(RuntimeError) as caught:
                await closing
            assert caught.value is failure
        assert gate.finished.is_set() and not pool.closed
        assert h.provider._pool is pool and h.provider._saver is original_saver
        records = [record for record in caplog.records if record.message == "deep_agent_checkpoint_close_failed"]
        assert len(records) == 1 and records[0].error_type == "RuntimeError"
        assert records[0].cancellation_count == (2 if cancel else 0)
        assert str(failure) not in caplog.text
        assert not any(record.message == "deep_agent_checkpoint_closed" for record in caplog.records)
        monkeypatch.setattr(pool, "close", gate.original)
        await h.provider.close()
        assert pool.closed and h.provider._pool is None and h.provider._saver is None
        assert not h.provider._initialized
        async with h.provider.open(owner=h.owner.runtime_owner) as reopened:
            assert h.provider._pool is not pool
            assert await reopened.aget_tuple(saved) == before
    finally:
        gate.release.set()
        await asyncio.gather(closing, return_exceptions=True)
        monkeypatch.setattr(pool, "close", gate.original)
