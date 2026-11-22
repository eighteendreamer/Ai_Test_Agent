"""The exact real Redis ACK can be withheld without changing other traffic."""
import asyncio
import os
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.infrastructure.redis_task_queue import RedisTaskQueue
from tests.redis_ack_fault_relay import redis_ack_gate


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires an explicitly owned loopback test Redis database")]


async def test_gate_holds_only_original_consumer_ack_and_preserves_other_commands(tmp_path):
    url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert url
    stream, group = "qa:test:ack-gate:" + uuid4().hex, "original-workers"
    original = RedisTaskQueue(url, stream=stream, group=group)
    admin = Redis.from_url(url)
    await original.connect()
    try:
        async with redis_ack_gate(url, stream=stream, group=group, consumer="original-B",
                output=tmp_path / "ack-gate.json") as gate:
            queue = RedisTaskQueue(gate.url, stream=stream, group=group)
            pending_ack = None
            try:
                await queue.connect()
                body = {"task_id": "B", "content": "字节\r\n" * 2048}
                message_id = await queue.enqueue(body)
                b, = await queue.consume(consumer="original-B", block_ms=1)
                assert b.payload == body and b.message_id == message_id
                assert await queue.ready(b, consumer="original-B")
                assert await queue.touch(b, consumer="original-B")
                assert await queue._client.eval("return 7", 1, stream, group, "original-B",
                    b.message_id, "ack", 0) == 7
                await queue.enqueue({"task_id": "A"})
                a, = await queue.consume(consumer="other-A", block_ms=1)
                assert await queue.ack_owned(a, consumer="other-A") == 1
                before = await admin.xrange(stream)
                pending_ack = asyncio.create_task(queue.ack_owned(b, consumer="original-B"))
                done, _ = await asyncio.wait({pending_ack}, timeout=.1)
                assert not done, "The target ACK reached Redis instead of the owned fault boundary"
                await asyncio.wait_for(gate.entered.wait(), 1)
                row, = await original.pending()
                assert row["message_id"] == b.message_id and row["consumer"] == "original-B"
                assert await admin.xrange(stream) == before
                assert gate.blocked == [{"stream": stream, "group": group, "consumer": "original-B",
                    "message_id": b.message_id, "action": "ack"}]
            finally:
                if pending_ack is not None:
                    pending_ack.cancel()
                    await asyncio.gather(pending_ack, return_exceptions=True)
                await queue.close()
        row, = await original.pending()
        assert row["message_id"] == b.message_id
        assert await original.ack_owned(b, consumer="original-B") == 1
        assert not await original.pending()
    finally:
        await admin.delete(stream, stream + ":dead_letter")
        await admin.aclose()
        await original.close()
