from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone

import pytest

from src.runtime.resource_lease_manager import RedisResourceLeaseManager, ResourceLease, ResourceUnavailable


class FakeRedis:
    def __init__(self): self.calls = []
    async def ping(self): return True
    async def hset(self, *args): self.calls.append(("hset", args))
    async def eval(self, *args):
        self.calls.append(("eval", args))
        if "EXISTS" in args[0]:
            return [7, "ok"]
        return 1
    async def get(self, key): return None


class RenewRedis(FakeRedis):
    def __init__(self, result, *, redis_time_ms=1_795_552_201_234, pttl_before_ms=-2, pttl_after_ms=-2):
        super().__init__()
        self.renew_result = result
        self.redis_time_ms = redis_time_ms
        self.pttl_before_ms = pttl_before_ms
        self.pttl_after_ms = pttl_after_ms

    async def eval(self, *args):
        if "PEXPIRE" in args[0]:
            self.calls.append(("eval", args))
            result = self.renew_result[0] if isinstance(self.renew_result, (list, tuple)) else self.renew_result
            return [result, self.redis_time_ms, self.pttl_before_ms, self.pttl_after_ms]
        return await super().eval(*args)


def test_claim_release_contract_carries_all_scope_identifiers():
    async def run():
        redis = FakeRedis()
        manager = RedisResourceLeaseManager("unused", client=redis)
        await manager.configure_quota(scope="global", identifier="all", limit=20)
        lease = await manager.acquire(
            resource_type="browser", resource_id="browser-1", worker_id="worker-1",
            lease_seconds=30, project_id="project-1", session_id="session-1",
            run_id="run-1", run_item_id="item-1", attempt_id="attempt-1",
        )
        assert lease.fencing_token == 7 and lease.resource_id == "browser-1"
        assert lease.lease_expire_at > datetime.now(timezone.utc)
        assert await manager.renew(lease, lease_seconds=30)
        assert await manager.release(lease)
        claim = next(call for call in redis.calls if call[0] == "eval")
        assert "project:project-1" in claim[1]
        assert "run:run-1" in claim[1]
        assert claim[1][1] == 7
        assert "qa:tasks:cleanup" in claim[1]
    asyncio.run(run())


def test_reap_decodes_complete_expired_lease_contract():
    class ReapRedis(FakeRedis):
        async def eval(self, *args):
            payload = {
                "resource_id": "docker-slot-0",
                "resource_type": "docker",
                "external_resource_id": "container-real-id",
                "project_id": "project-1",
                "session_id": "session-1",
                "turn_id": "turn-1",
                "run_id": "run-1",
                "run_item_id": "item-1",
                "attempt_id": "attempt-1",
                "worker_id": "worker-1",
                "lease_token": "lease-1",
                "fencing_token": 7,
                "request_id": "request-1",
                "trace_id": "trace-1",
            }
            return [json.dumps(payload)]

    async def run():
        manager = RedisResourceLeaseManager("unused", client=ReapRedis())
        expired = await manager.reap_expired()
        assert len(expired) == 1
        assert expired[0].resource_id == "docker-slot-0"
        assert expired[0].external_resource_id == "container-real-id"
        assert expired[0].fencing_token == 7

    asyncio.run(run())


def test_invalid_resource_parts_are_rejected():
    async def run():
        manager = RedisResourceLeaseManager("unused", client=FakeRedis())
        with pytest.raises(ValueError):
            await manager.acquire(resource_type="browser", resource_id="bad/key", worker_id="w", lease_seconds=1)
    asyncio.run(run())


@pytest.mark.parametrize("result,reason", [([-1], "lease_missing"), ([-2], "lease_owner_changed")])
@pytest.mark.asyncio
async def test_renew_rejection_preserves_boolean_contract_and_logs_safe_reason(caplog, result, reason):
    redis = RenewRedis(result)
    manager = RedisResourceLeaseManager("unused", client=redis)
    lease = await manager.acquire(resource_type="agent", resource_id="agent-1", worker_id="worker-1",
        lease_seconds=3, session_id="session-1", run_id="run-1", run_item_id="item-1",
        attempt_id="attempt-1")

    with caplog.at_level(logging.WARNING, logger="src.runtime.resource_lease_manager"):
        assert not await manager.renew(lease, lease_seconds=3)

    records = [record for record in caplog.records if record.message == "resource_lease_renew_lost"]
    assert len(records) == 1
    assert records[0].resource_type == "agent"
    assert records[0].lease_renew_reason == reason
    assert records[0].resource_id == "agent-1"
    assert records[0].worker_id == "worker-1"
    assert records[0].request_id == lease.request_id
    assert records[0].trace_id == lease.trace_id
    assert records[0].session_id == "session-1"
    assert records[0].run_id == "run-1"
    assert records[0].run_item_id == "item-1"
    assert records[0].attempt_id == "attempt-1"
    assert records[0].fencing_token == 7
    assert type(records[0].start_steady_ns) is int
    assert type(records[0].end_steady_ns) is int
    assert records[0].start_steady_ns <= records[0].end_steady_ns
    assert records[0].lease_renew_operation_seconds >= 0
    assert records[0].lease_renew_operation_seconds == pytest.approx(
        (records[0].end_steady_ns - records[0].start_steady_ns) / 1_000_000_000
    )
    assert "lease_token" not in records[0].__dict__


@pytest.mark.asyncio
async def test_renew_with_diagnostics_reuses_classification_and_duration():
    manager = RedisResourceLeaseManager("unused", client=RenewRedis([-1]))
    lease = await manager.acquire(resource_type="agent", resource_id="agent-1", worker_id="worker-1",
        lease_seconds=3)

    outcome = await manager.renew_with_diagnostics(lease, lease_seconds=3)

    assert not outcome.renewed
    assert outcome.reason == "lease_missing"
    assert outcome.operation_seconds >= 0


def test_watchdog_renews_outside_the_asyncio_event_loop(monkeypatch):
    import time
    import src.runtime.resource_lease_manager as module

    class SyncClient:
        calls = []
        @classmethod
        def from_url(cls, *args, **kwargs):
            return cls()
        def eval(self, *args):
            self.calls.append(args)
            return [1, 1_795_552_201_234, 1_900, 3_000]
        def close(self):
            return None

    monkeypatch.setattr(module, "SyncRedis", SyncClient)
    manager = RedisResourceLeaseManager("redis://watchdog-test")
    lease = ResourceLease(resource_id="agent-1", resource_type="agent", project_id=None,
        session_id="session-1", run_id="run-1", run_item_id="item-1", attempt_id="attempt-1",
        worker_id="worker-1", lease_token="lease-1", fencing_token=7,
        lease_expire_at=datetime.now(timezone.utc))
    watchdog = manager.start_watchdog(lease, lease_seconds=2, interval_seconds=.05)
    # Simulate a blocked event loop: the watchdog is scheduled by the OS.
    time.sleep(.16)
    watchdog.stop()
    assert len(SyncClient.calls) >= 2
    assert SyncClient.calls[0][0] == module.RENEW


@pytest.mark.asyncio
async def test_renew_rejection_keeps_atomic_redis_clock_and_ttl_sample(caplog):
    redis = RenewRedis(
        [-1],
        redis_time_ms=1_795_552_201_234,
        pttl_before_ms=-2,
        pttl_after_ms=-2,
    )
    manager = RedisResourceLeaseManager("unused", client=redis)
    lease = await manager.acquire(
        resource_type="agent", resource_id="agent-1", worker_id="worker-1", lease_seconds=3,
    )

    with caplog.at_level(logging.WARNING, logger="src.runtime.resource_lease_manager"):
        renewal = await manager.renew_with_diagnostics(lease, lease_seconds=3)

    record, = [record for record in caplog.records if record.message == "resource_lease_renew_lost"]
    assert not renewal.renewed and renewal.reason == "lease_missing"
    assert renewal.redis_time_ms == record.lease_redis_time_ms == 1_795_552_201_234
    assert renewal.pttl_before_ms == record.lease_pttl_before_ms == -2
    assert renewal.pttl_after_ms == record.lease_pttl_after_ms == -2
    assert "lease_token" not in record.__dict__


def test_renew_redis_clock_and_ttl_are_rendered_as_safe_diagnostics():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    record = logging.LogRecord("resource-lease", logging.WARNING, "", 1,
        "resource_lease_renew_lost", (), None)
    record.__dict__.update(
        request_id="request-1", trace_id="trace-1", session_id="session-1",
        turn_id="turn-1", run_id="run-1", run_item_id="item-1", worker_id="worker-1",
        resource_id="agent-1", attempt_id="attempt-1", resource_type="agent",
        lease_renew_reason="lease_missing", fencing_token=7,
        lease_redis_time_ms=1_795_552_201_234, lease_pttl_before_ms=-2, lease_pttl_after_ms=-2,
        lease_token="private-lease-token",
    )
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)

    assert '"lease_redis_time_ms":1795552201234' in rendered
    assert '"lease_pttl_before_ms":-2' in rendered
    assert '"lease_pttl_after_ms":-2' in rendered
    assert "private-lease-token" not in rendered


def test_renew_rejection_reason_is_rendered_without_lease_capabilities():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    record = logging.LogRecord("resource-lease", logging.WARNING, "", 1,
        "resource_lease_renew_lost", (), None)
    record.__dict__.update(request_id="request-1", trace_id="trace-1", session_id="session-1",
        turn_id="turn-1", run_id="run-1", run_item_id="item-1", worker_id="worker-1",
        resource_id="agent-1", attempt_id="attempt-1", resource_type="agent", lease_renew_reason="lease_missing",
        fencing_token=7,
        start_steady_ns=1_000_000_000, end_steady_ns=1_125_000_000,
        lease_renew_operation_seconds=0.125, lease_redis_time_ms=1_795_552_201_234,
        lease_pttl_before_ms=-2, lease_pttl_after_ms=-2,
        lease_token="private-lease-token")

    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)

    assert "resource_lease_renew_lost" in rendered
    assert "attempt-1" in rendered
    assert '"resource_type":"agent"' in rendered
    assert '"lease_renew_reason":"lease_missing"' in rendered
    assert '"fencing_token":7' in rendered
    assert '"start_steady_ns":1000000000' in rendered
    assert '"end_steady_ns":1125000000' in rendered
    assert '"lease_renew_operation_seconds":0.125' in rendered
    assert '"lease_redis_time_ms":1795552201234' in rendered
    assert '"lease_pttl_before_ms":-2' in rendered
    assert '"lease_pttl_after_ms":-2' in rendered
    assert "private-lease-token" not in rendered
