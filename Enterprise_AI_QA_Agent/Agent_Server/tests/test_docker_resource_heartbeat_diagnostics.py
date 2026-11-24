from __future__ import annotations

import os
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.core.config import get_settings
from src.runtime.docker_resource_manager import DockerResourceManager
from src.runtime.resource_lease_manager import RedisResourceLeaseManager, ResourceLeaseRenewal


@pytest.mark.asyncio
async def test_docker_heartbeat_keeps_atomic_renewal_diagnostics(caplog, monkeypatch):
    renewal = ResourceLeaseRenewal(
        renewed=False,
        reason="lease_missing",
        operation_seconds=0.012,
        redis_time_ms=1_795_267_951_405,
        pttl_before_ms=-2,
        pttl_after_ms=-2,
    )

    class Manager:
        async def renew_with_diagnostics(self, lease, *, lease_seconds):
            assert lease.resource_id == "docker-slot-diagnostic"
            assert lease_seconds == 2
            return renewal

        async def renew(self, *args, **kwargs):
            raise AssertionError("native diagnostics must be used")

    settings = SimpleNamespace(
        orchestration=SimpleNamespace(resource_default_lease_seconds=2),
    )
    monkeypatch.setattr("src.runtime.docker_resource_manager.asyncio.sleep", _no_wait)
    lease = SimpleNamespace(resource_id="docker-slot-diagnostic")

    with pytest.raises(RuntimeError, match="heartbeat rejected"):
        await DockerResourceManager(settings)._heartbeat(Manager(), lease)

    record = next(item for item in caplog.records if item.message == "docker_resource_heartbeat_failed")
    assert record.lease_renew_reason == "lease_missing"
    assert record.lease_renew_operation_seconds == 0.012
    assert record.lease_redis_time_ms == 1_795_267_951_405
    assert record.lease_pttl_before_ms == record.lease_pttl_after_ms == -2


@pytest.mark.asyncio
async def test_docker_heartbeat_keeps_custom_renew_injection_compatible(caplog, monkeypatch):
    class Manager:
        async def renew_with_diagnostics(self, *args, **kwargs):
            raise AssertionError("the injected renewal must remain the compatibility seam")

        async def renew(self, *args, **kwargs):
            return True

    manager = Manager()

    async def rejected(*args, **kwargs):
        return False

    manager.renew = rejected
    settings = SimpleNamespace(
        orchestration=SimpleNamespace(resource_default_lease_seconds=2),
    )
    monkeypatch.setattr("src.runtime.docker_resource_manager.asyncio.sleep", _no_wait)

    with pytest.raises(RuntimeError, match="heartbeat rejected"):
        await DockerResourceManager(settings)._heartbeat(manager, SimpleNamespace(resource_id="docker-slot-injected"))

    record = next(item for item in caplog.records if item.message == "docker_resource_heartbeat_failed")
    assert record.lease_renew_reason == "renew_rejected"
    assert record.lease_redis_time_ms is None


@pytest.mark.skipif(os.environ.get("RUN_LIVE_REDIS_TESTS") != "1", reason="requires isolated Redis")
@pytest.mark.asyncio
async def test_docker_heartbeat_reads_atomic_diagnostics_from_isolated_redis(caplog, monkeypatch):
    settings = get_settings().model_copy(deep=True)
    settings.orchestration.resource_default_lease_seconds = 2
    manager = RedisResourceLeaseManager(
        settings.database.redis_url,
        key_prefix=f"qa:test:docker-heartbeat:{uuid4().hex}",
        cleanup_stream=f"qa:test:docker-heartbeat:cleanup:{uuid4().hex}",
    )
    await manager.connect()
    try:
        await manager.configure_quota(scope="global", identifier="all", limit=1)
        lease = await manager.acquire(
            resource_type="docker", resource_id="docker-slot-diagnostic", worker_id="heartbeat-test", lease_seconds=5,
        )
        await manager._client.delete(manager._lease_key(lease.resource_type, lease.resource_id))
        monkeypatch.setattr("src.runtime.docker_resource_manager.asyncio.sleep", _no_wait)

        with pytest.raises(RuntimeError, match="heartbeat rejected"):
            await DockerResourceManager(settings)._heartbeat(manager, lease)

        record = next(item for item in caplog.records if item.message == "docker_resource_heartbeat_failed")
        assert record.lease_renew_reason == "lease_missing"
        assert record.lease_redis_time_ms > 0
        assert record.lease_pttl_before_ms == record.lease_pttl_after_ms == -2
    finally:
        keys = [key async for key in manager._client.scan_iter(match=manager._key("*"))]
        if keys:
            await manager._client.delete(*keys)
        await manager.close()


async def _no_wait(_seconds):
    return None
