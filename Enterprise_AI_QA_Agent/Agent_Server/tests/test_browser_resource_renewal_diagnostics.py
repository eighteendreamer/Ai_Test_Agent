from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.runtime.browser_resource_manager import BrowserAllocation, BrowserResourceManager
from src.runtime.resource_lease_manager import (
    ResourceLease,
    ResourceLeaseRenewal,
    ResourceUnavailable,
)


def _allocation() -> BrowserAllocation:
    return BrowserAllocation(
        allocation_id="a" * 32,
        generation=1,
        lease=ResourceLease(
            resource_id="browser:diagnostic",
            resource_type="browser",
            project_id="project",
            session_id="session",
            run_id=None,
            run_item_id=None,
            attempt_id="attempt",
            worker_id="worker",
            lease_token="lease-token",
            fencing_token=1,
            lease_expire_at=datetime.now(timezone.utc),
        ),
        environment={},
    )


@pytest.mark.asyncio
async def test_browser_validation_preserves_atomic_renewal_diagnostics(caplog):
    renewal = ResourceLeaseRenewal(
        renewed=False,
        reason="lease_missing",
        operation_seconds=0.012,
        redis_time_ms=1_795_267_951_405,
        pttl_before_ms=-2,
        pttl_after_ms=-2,
    )

    class Manager:
        namespace = "diagnostic"

        async def renew_with_diagnostics(self, lease, *, lease_seconds):
            assert lease.resource_id == "browser:diagnostic"
            assert lease_seconds == 2
            return renewal

    settings = SimpleNamespace(
        orchestration=SimpleNamespace(resource_default_lease_seconds=2),
    )
    resources = BrowserResourceManager(settings, lease_manager=Manager(), allocations=SimpleNamespace())

    with pytest.raises(ResourceUnavailable) as raised:
        await resources.validate(_allocation())

    assert raised.value.reason == "browser_lease_lost"
    assert raised.value.diagnostics == {
        "lease_renew_reason": "lease_missing",
        "lease_renew_operation_seconds": 0.012,
        "lease_redis_time_ms": 1_795_267_951_405,
        "lease_pttl_before_ms": -2,
        "lease_pttl_after_ms": -2,
    }
    record = next(item for item in caplog.records if item.message == "browser_lease_validation_failed")
    assert record.allocation_id == "a" * 32
    assert record.resource_id == "browser:diagnostic"
    assert record.fencing_token == 1
    assert record.reason == "browser_lease_lost"
    for key, value in raised.value.diagnostics.items():
        assert getattr(record, key) == value
    assert "lease-token" not in str(record.__dict__)


@pytest.mark.asyncio
async def test_browser_lease_watcher_logs_atomic_renewal_diagnostics(caplog):
    runtime = PythonPlaywrightCliRuntime.__new__(PythonPlaywrightCliRuntime)
    runtime._resource_manager = SimpleNamespace(
        watch=AsyncMock(
            side_effect=ResourceUnavailable(
                "browser_lease_lost",
                diagnostics={
                    "lease_renew_reason": "lease_missing",
                    "lease_renew_operation_seconds": 0.012,
                    "lease_redis_time_ms": 1_795_267_951_405,
                    "lease_pttl_before_ms": -2,
                    "lease_pttl_after_ms": -2,
                },
            )
        )
    )
    runtime._session_commands = {}
    runtime.close_session = AsyncMock()
    session = SimpleNamespace(name="diagnostic", allocation=_allocation(), lease_error=None)

    with caplog.at_level("WARNING"):
        await runtime._watch_lease(session)

    record = next(item for item in caplog.records if item.message == "browser_resource_lease_stopped")
    assert record.reason == "lease_missing"
    assert record.lease_renew_operation_seconds == 0.012
    assert record.lease_redis_time_ms == 1_795_267_951_405
    assert record.lease_pttl_before_ms == record.lease_pttl_after_ms == -2
    runtime.close_session.assert_awaited_once_with("diagnostic", allocation_id="a" * 32)
