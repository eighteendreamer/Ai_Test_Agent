"""A live injected Redis connection is the sole resource ownership port."""
import asyncio
import threading

import pytest

from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from tests.test_agent_task_dispatch import harness, payload, delivery


@pytest.mark.asyncio
async def test_dispatcher_renews_through_its_injected_client_without_a_second_connection(harness):
    h = harness
    # Constructor injection is an existing supported port. A URL is only the
    # fallback for creating a client; it must not create a second authority.
    manager = RedisResourceLeaseManager("redis://127.0.0.1:1/15", client=h.redis,
        key_prefix=h.prefix, socket_timeout_seconds=.1)
    await manager.connect()
    h.dispatcher._resources = manager
    h.runtime.finish = asyncio.Event()
    accepted = await h.dispatcher.submit(h.session_id, payload("keep one Redis authority"))
    execution = asyncio.create_task(h.dispatcher.handle(await delivery(h, accepted), worker_id="injected-redis-worker"))
    try:
        await asyncio.wait_for(h.runtime.entered.wait(), 10)
        await asyncio.sleep(.35)  # Multiple original control/renewal intervals.
        h.runtime.finish.set()
        await asyncio.wait_for(execution, 15)
        completed = await h.tasks.get(accepted.task.id)
        assert completed.status == "completed" and completed.result_status == "completed"
        assert len(h.runtime.calls) == 1
        assert not await manager.list_active()
        assert not [thread for thread in threading.enumerate() if thread.name == "qa-resource-lease-watchdog"]
    finally:
        h.runtime.finish.set()
        if not execution.done():
            execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
