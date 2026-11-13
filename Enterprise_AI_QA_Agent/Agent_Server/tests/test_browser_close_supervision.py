"""A requested close owns the supervisor before revoking its own Redis lease."""
import asyncio
import os

import pytest

from src.runtime.resource_lease_manager import ExpiredResourceLease
from test_live_browser_leases import harness,command

pytestmark=pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS")!="1",reason="requires PG/Redis and Chromium")


@pytest.mark.asyncio
async def test_explicit_close_cannot_be_cancelled_by_its_own_lease_supervisor(harness,monkeypatch):
    service=harness.service()
    result=await command(service)
    assert result["status"]=="success"
    session=next(iter(service._playwright_cli._sessions.values()))
    allocation=(await harness.allocations.get_many([session.allocation.allocation_id],namespace=harness.prefix))[
        session.allocation.allocation_id]
    lease=ExpiredResourceLease.from_payload(allocation["lease_record"])
    retire=harness.manager.retire
    async def delayed_retire(value):
        result=await retire(value)
        # Reproduce the real red sample's handoff: the old watch polls the
        # revoked lease before the receipt-owned destructor can cancel it.
        await asyncio.sleep(1)
        return result
    monkeypatch.setattr(harness.manager,"retire",delayed_retire)
    result=await command(service,["close"])
    assert result["status"]=="success"
    assert session.name not in service._playwright_cli._sessions
    assert session.lease_watch.done() and not await harness.manager.usage_snapshot()
    confirmed=await harness.receipts.completed("task_cleanup_"+lease.lease_token,
        allocation_id=lease.allocation_id,lease=lease,namespace=harness.prefix)
    assert confirmed
