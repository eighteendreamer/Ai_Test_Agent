"""Atomic Redis resource leases for Browser/Docker/account/environment isolation."""

from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from dataclasses import dataclass,replace
from datetime import datetime, timedelta, timezone
from time import perf_counter_ns
from typing import Any

from redis.asyncio import Redis
from redis import Redis as SyncRedis

from src.application.observability.business_metrics import (
    resource_acquire_total,
    resource_lease_expired_total,
    resource_lease_renew_lost_total,
    resource_release_errors_total,
)
from src.core.request_context import get_request_context, new_id
from src.schemas.browser_cleanup_query import BrowserProcessIdentity
from src.runtime.resource_lease_scripts import (
    BIND,
    CLAIM,
    COMPLETE_CLEANUP,
    ENQUEUE_ORPHAN,
    REAP,
    RECONCILE_QUOTA,
    RELEASE,
    RETIRE,
    RENEW,
)

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class ResourceLease:
    resource_id: str
    resource_type: str
    project_id: str | None
    session_id: str | None
    run_id: str | None
    run_item_id: str | None
    attempt_id: str | None
    worker_id: str
    lease_token: str
    fencing_token: int
    lease_expire_at: datetime
    request_id: str | None = None
    trace_id: str | None = None
    turn_id: str | None = None


@dataclass(frozen=True)
class ResourceLeaseRenewal:
    renewed: bool
    reason: str | None = None
    operation_seconds: float = 0.0
    redis_time_ms: int | None = None
    pttl_before_ms: int | None = None
    pttl_after_ms: int | None = None


class ResourceLeaseWatchdog:
    """Renew a resource lease outside a potentially blocked asyncio loop."""

    def __init__(self, manager: "RedisResourceLeaseManager", lease: ResourceLease,
                 *, lease_seconds: int, interval_seconds: float | None = None) -> None:
        self._manager = manager
        self._lease = lease
        self._lease_seconds = int(lease_seconds)
        self._interval = max(0.05, float(interval_seconds or lease_seconds / 3))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._failure_reason: str | None = None

    @property
    def failure_reason(self) -> str | None:
        return self._failure_reason

    def start(self) -> "ResourceLeaseWatchdog":
        if self._thread is not None:
            raise RuntimeError("Resource lease watchdog already started")
        self._thread = threading.Thread(target=self._run, name="qa-resource-lease-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(max(0.0, float(timeout)))

    def _run(self) -> None:
        client = None
        try:
            client = SyncRedis.from_url(self._manager._redis_url, decode_responses=True,
                socket_timeout=self._manager._socket_timeout_seconds,
                socket_connect_timeout=self._manager._socket_timeout_seconds)
            while not self._stop.wait(self._interval):
                result = client.eval(
                    RENEW, 2,
                    self._manager._lease_key(self._lease.resource_type, self._lease.resource_id),
                    self._manager._key("lease:registry"),
                    self._lease.lease_token, int(self._lease_seconds * 1000),
                )
                status = int(result[0] if isinstance(result, (list, tuple)) else result or 0)
                if status == 1:
                    continue
                self._failure_reason = {-2: "lease_owner_changed", -1: "lease_missing",
                    0: "lease_not_extended"}.get(status, "unexpected_renew_result")
                LOGGER.warning("resource_lease_watchdog_lost", extra={
                    "resource_id": self._lease.resource_id,
                    "resource_type": self._lease.resource_type,
                    "worker_id": self._lease.worker_id,
                    "session_id": self._lease.session_id,
                    "turn_id": self._lease.turn_id,
                    "run_id": self._lease.run_id,
                    "run_item_id": self._lease.run_item_id,
                    "attempt_id": self._lease.attempt_id,
                    "fencing_token": self._lease.fencing_token,
                    "lease_renew_reason": self._failure_reason,
                    "automatic_replay": False,
                })
                return
        except Exception as exc:
            self._failure_reason = "watchdog_exception"
            LOGGER.warning("resource_lease_watchdog_failed", extra={
                "resource_id": self._lease.resource_id,
                "resource_type": self._lease.resource_type,
                "worker_id": self._lease.worker_id,
                "error_type": type(exc).__name__,
                "automatic_replay": False,
            })
        finally:
            if client is not None:
                try:
                    client.close()
                except Exception:
                    pass


@dataclass(frozen=True)
class ExpiredResourceLease:
    resource_id: str
    resource_type: str
    external_resource_id: str | None
    project_id: str | None
    session_id: str | None
    turn_id: str | None
    run_id: str | None
    run_item_id: str | None
    attempt_id: str | None
    worker_id: str
    lease_token: str
    fencing_token: int
    request_id: str
    trace_id: str
    allocation_id: str | None = None
    browser_process_pid: int | None = None
    browser_process_created_at: float | None = None

    def __post_init__(self):
        if self.browser_process_pid is not None or self.browser_process_created_at is not None:
            if self.resource_type!="browser" or not self.allocation_id or self.external_resource_id!=self.allocation_id:
                raise ValueError("Process cleanup requires the original browser allocation")
            BrowserProcessIdentity(pid=self.browser_process_pid,created_at=self.browser_process_created_at)

    @property
    def browser_process(self):
        if self.browser_process_pid is None:
            return None
        return BrowserProcessIdentity(pid=self.browser_process_pid,created_at=self.browser_process_created_at)

    def allocation_lease(self):
        return replace(self,browser_process_pid=None,browser_process_created_at=None)

    @classmethod
    def from_payload(cls, payload: dict[str, Any]) -> "ExpiredResourceLease":
        version=payload.get("schema_version",1)
        targeted=payload.get("browser_process_pid") is not None or payload.get("browser_process_created_at") is not None
        if type(version) is not int or version not in (1,2) or (version==2)!=targeted:
            raise ValueError("Cleanup delivery version differs from its process target")
        required = ("resource_id", "resource_type", "worker_id", "lease_token")
        missing = [field for field in required if not str(payload.get(field) or "").strip()]
        if missing:
            raise ValueError(f"Expired resource lease is missing: {', '.join(missing)}")
        lease_token = str(payload["lease_token"])
        external_id=_optional_text(payload.get("external_resource_id"))
        # Browser prepare persists this exact external identity before Redis's
        # external-field ACK. A legacy schema-1 delivery from that window still
        # names the same allocation; process-instance deliveries stay strict.
        if (payload.get("resource_type")=="browser" and not targeted
                and payload.get("external_resource_id") is None):
            external_id=_optional_text(payload.get("allocation_id"))
        return cls(
            resource_id=str(payload["resource_id"]),
            resource_type=str(payload["resource_type"]),
            external_resource_id=external_id,
            project_id=_optional_text(payload.get("project_id")),
            session_id=_optional_text(payload.get("session_id")),
            turn_id=_optional_text(payload.get("turn_id")),
            run_id=_optional_text(payload.get("run_id")),
            run_item_id=_optional_text(payload.get("run_item_id")),
            attempt_id=_optional_text(payload.get("attempt_id")),
            worker_id=str(payload["worker_id"]),
            lease_token=lease_token,
            fencing_token=int(payload.get("fencing_token") or 0),
            request_id=str(payload.get("request_id") or f"req_cleanup_{lease_token}"),
            trace_id=str(payload.get("trace_id") or f"trace_cleanup_{lease_token}"),
            allocation_id=_optional_text(payload.get("allocation_id")),
            browser_process_pid=payload.get("browser_process_pid"),
            browser_process_created_at=payload.get("browser_process_created_at"),
        )


class ResourceUnavailable(RuntimeError):
    def __init__(self, reason: str, *, diagnostics: dict[str, Any] | None = None) -> None:
        super().__init__(reason)
        self.reason = reason
        self.diagnostics = dict(diagnostics or {})


class RedisResourceLeaseManager:
    """One Redis-backed ownership contract shared by every resource type."""

    def __init__(
        self,
        redis_url: str,
        *,
        socket_timeout_seconds: float = 5.0,
        cleanup_stream: str = "qa:tasks:cleanup",
        client: Redis | Any | None = None,
        key_prefix: str = "qa",
    ) -> None:
        self._redis_url = redis_url
        self._client = client
        self._socket_timeout_seconds = socket_timeout_seconds
        self._cleanup_stream = cleanup_stream
        _validate_part(key_prefix, "key_prefix")
        self._prefix = key_prefix
        if socket_timeout_seconds <= 0:
            raise ValueError("Resource lease Redis timeout must be positive")

    async def connect(self) -> None:
        if self._client is None:
            self._client = Redis.from_url(self._redis_url, decode_responses=True,
                                          socket_timeout=self._socket_timeout_seconds,
                                          socket_connect_timeout=self._socket_timeout_seconds)
        await self._client.ping()

    def start_watchdog(self, lease: ResourceLease, *, lease_seconds: int,
                       interval_seconds: float | None = None) -> ResourceLeaseWatchdog | None:
        if lease_seconds <= 0:
            raise ValueError("Resource watchdog lease_seconds must be positive")
        # Test doubles and in-memory resource ports do not expose the shared
        # Redis URL contract. Keep their existing deterministic monitor path.
        if self._client is not None and not isinstance(self._client, Redis):
            return None
        return ResourceLeaseWatchdog(self, lease, lease_seconds=lease_seconds,
            interval_seconds=interval_seconds).start()

    @property
    def namespace(self) -> str:
        return self._prefix

    async def prepare_allocation(self, lease: ResourceLease, allocation_id: str) -> bool:
        if not re.fullmatch(r"[a-f0-9]{32}", allocation_id):
            raise ValueError("Invalid resource allocation ID")
        return bool(await self._client.eval(
            BIND, 2, self._lease_key(lease.resource_type, lease.resource_id), self._key("lease:metadata"),
            lease.lease_token, allocation_id, lease.fencing_token, "allocation_id",
        ))

    async def enqueue_orphan_cleanup(self, payload: dict[str, Any], *, stream: str | None = None) -> bool:
        lease = ExpiredResourceLease.from_payload(payload)
        return bool(await self._client.eval(
            ENQUEUE_ORPHAN, 3, self._lease_key(lease.resource_type, lease.resource_id),
            stream or self._cleanup_stream, self._key("cleanup:inventory_deliveries"),
            json.dumps(payload, ensure_ascii=False),
        ))

    async def complete_orphan_delivery(self, task_id: str) -> None:
        await self._client.hdel(self._key("cleanup:inventory_deliveries"), task_id)

    async def close(self) -> None:
        if self._client is not None and hasattr(self._client, "aclose"):
            await self._client.aclose()

    async def configure_quota(self, *, scope: str, identifier: str, limit: int) -> None:
        field = _quota_field(scope, identifier)
        await self._client.hset(self._key("quota:limits"), field, max(0, int(limit)))

    async def acquire(
        self,
        *,
        resource_type: str,
        resource_id: str,
        worker_id: str,
        lease_seconds: int,
        project_id: str | None = None,
        session_id: str | None = None,
        run_id: str | None = None,
        run_item_id: str | None = None,
        attempt_id: str | None = None,
        cleanup_stream: str | None = None,
    ) -> ResourceLease:
        _validate_part(resource_type, "resource_type")
        _validate_part(resource_id, "resource_id")
        _validate_part(worker_id, "worker_id")
        if lease_seconds <= 0:
            raise ValueError("lease_seconds must be positive")
        quota_fields = _lease_quota_fields(resource_type, project_id, run_id)
        lease_token = uuid.uuid4().hex
        context = get_request_context()
        request_id = context.request_id if context is not None else new_id("req")
        trace_id = context.trace_id if context is not None else new_id("trace")
        turn_id = context.turn_id if context is not None else None
        payload = json.dumps({
            "resource_id": resource_id, "resource_type": resource_type,
            "project_id": project_id, "session_id": session_id, "run_id": run_id,
            "run_item_id": run_item_id, "attempt_id": attempt_id, "worker_id": worker_id,
            "lease_token": lease_token, "request_id": request_id,
            "trace_id": trace_id, "turn_id": turn_id,
            "cleanup_stream": cleanup_stream or self._cleanup_stream,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }, ensure_ascii=False, separators=(",", ":"))
        result = await self._client.eval(
            CLAIM, 7, self._lease_key(resource_type, resource_id),
            self._key("fencing:" + resource_type), self._key("quota:usage"), self._key("quota:limits"),
            self._key("lease:registry"), self._key("lease:metadata"), self._cleanup_stream,
            payload, lease_token, int(lease_seconds * 1000), *quota_fields,
        )
        if not result or int(result[0]) == 0:
            resource_acquire_total().labels(resource_type=resource_type, result="unavailable").inc()
            reason = result[1] if len(result) > 1 else "resource_busy"
            if isinstance(reason, bytes):
                reason = reason.decode("utf-8", errors="replace")
            raise ResourceUnavailable(str(reason or "resource_busy"))
        fencing = int(result[0])
        resource_acquire_total().labels(resource_type=resource_type, result="ok").inc()
        return ResourceLease(
            resource_id=resource_id, resource_type=resource_type, project_id=project_id,
            session_id=session_id, run_id=run_id, run_item_id=run_item_id,
            attempt_id=attempt_id, worker_id=worker_id, lease_token=lease_token,
            fencing_token=fencing,
            lease_expire_at=datetime.now(timezone.utc) + timedelta(seconds=lease_seconds),
            request_id=request_id, trace_id=trace_id, turn_id=turn_id,
        )

    async def renew_with_diagnostics(self, lease: ResourceLease, *, lease_seconds: int) -> ResourceLeaseRenewal:
        operation_started = perf_counter_ns()
        result = await self._client.eval(
            RENEW, 2, self._lease_key(lease.resource_type, lease.resource_id), self._key("lease:registry"),
            lease.lease_token, int(lease_seconds * 1000),
        )
        operation_ended = perf_counter_ns()
        operation_seconds = (operation_ended - operation_started) / 1_000_000_000
        redis_time_ms = pttl_before_ms = pttl_after_ms = None
        if isinstance(result, (list, tuple)):
            if len(result) not in {1, 4}:
                raise ValueError("Redis lease renewal returned an unsupported result shape")
            if len(result) == 4:
                try:
                    redis_time_ms, pttl_before_ms, pttl_after_ms = (int(value) for value in result[1:])
                except (TypeError, ValueError) as exc:
                    raise ValueError("Redis lease renewal returned invalid clock/TTL diagnostics") from exc
            result = result[0] if result else 0
        result = int(result or 0)
        renewed = result == 1
        reason = None
        if not renewed:
            resource_lease_renew_lost_total().labels(resource_type=lease.resource_type).inc()
            reason = {-2: "lease_owner_changed", -1: "lease_missing", 0: "lease_not_extended"}.get(
                result, "unexpected_renew_result")
            LOGGER.warning("resource_lease_renew_lost", extra={
                "request_id": lease.request_id,
                "trace_id": lease.trace_id,
                "session_id": lease.session_id,
                "turn_id": lease.turn_id,
                "run_id": lease.run_id,
                "run_item_id": lease.run_item_id,
                "attempt_id": lease.attempt_id,
                "resource_id": lease.resource_id,
                "resource_type": lease.resource_type,
                "worker_id": lease.worker_id,
                "fencing_token": lease.fencing_token,
                "lease_renew_reason": reason,
                "lease_renew_operation_seconds": operation_seconds,
                "start_steady_ns": operation_started,
                "end_steady_ns": operation_ended,
                "lease_redis_time_ms": redis_time_ms,
                "lease_pttl_before_ms": pttl_before_ms,
                "lease_pttl_after_ms": pttl_after_ms,
            })
        return ResourceLeaseRenewal(
            renewed=renewed,
            reason=reason,
            operation_seconds=operation_seconds,
            redis_time_ms=redis_time_ms,
            pttl_before_ms=pttl_before_ms,
            pttl_after_ms=pttl_after_ms,
        )

    async def renew(self, lease: ResourceLease, *, lease_seconds: int) -> bool:
        return (await self.renew_with_diagnostics(lease, lease_seconds=lease_seconds)).renewed

    async def acquire_first_available(self, *, resource_type: str, resource_ids: list[str], **kwargs) -> ResourceLease:
        """Atomically claim the first free slot; all slots share normal quotas."""
        if not resource_ids:
            resource_acquire_total().labels(resource_type=resource_type, result="unavailable").inc()
            raise ResourceUnavailable(f"{resource_type}_capacity")
        last_reason = f"{resource_type}_capacity"
        for resource_id in resource_ids:
            try:
                return await self.acquire(resource_type=resource_type, resource_id=resource_id, **kwargs)
            except ResourceUnavailable as exc:
                last_reason = exc.reason
        raise ResourceUnavailable(last_reason or f"{resource_type}_capacity")

    async def release(self, lease: ResourceLease) -> bool:
        """Release a call-scoped lock; resource lifetimes must use retire()."""
        quota_fields = _lease_quota_fields(lease.resource_type, lease.project_id, lease.run_id)
        result = await self._client.eval(
            RELEASE, 4, self._lease_key(lease.resource_type, lease.resource_id),
            self._key("quota:usage"), self._key("lease:registry"), self._key("lease:metadata"),
            lease.lease_token, *quota_fields,
        )
        if not result:
            resource_release_errors_total().labels(resource_type=lease.resource_type).inc()
        return bool(result)

    async def retire(self, lease: ResourceLease) -> bool:
        """End execution ownership without forgetting pending external cleanup.

        Unbound logical leases release immediately. Bound resources atomically
        enter the cleanup stream and retain quota until its durable receipt.
        A repeated retirement of the same pending owner is idempotent.
        """
        result = int(await self._client.eval(
            RETIRE, 5, self._lease_key(lease.resource_type, lease.resource_id),
            self._key("quota:usage"), self._key("lease:registry"),
            self._key("lease:metadata"), self._cleanup_stream,
            lease.lease_token, lease.fencing_token,
        ))
        if not result:
            resource_release_errors_total().labels(resource_type=lease.resource_type).inc()
        event = ("resource_cleanup_handoff" if result == 2
                 else "resource_lease_retired" if result == 1
                 else "resource_lease_retire_rejected")
        LOGGER.log(logging.INFO if result else logging.WARNING, event, extra={
            "resource_id": lease.resource_id, "resource_type": lease.resource_type,
            "project_id": lease.project_id, "session_id": lease.session_id,
            "run_id": lease.run_id, "run_item_id": lease.run_item_id,
            "attempt_id": lease.attempt_id, "worker_id": lease.worker_id,
            "request_id": lease.request_id, "trace_id": lease.trace_id,
            "turn_id": lease.turn_id, "fencing_token": lease.fencing_token,
            "cleanup_stream": self._cleanup_stream if result == 2 else None,
        })
        return bool(result)

    async def bind(self, lease: ResourceLease, external_resource_id: str) -> bool:
        if not external_resource_id or len(str(external_resource_id)) > 240:
            raise ValueError("external_resource_id must be a nonempty bounded string")
        bound = bool(await self._client.eval(
            BIND, 2, self._lease_key(lease.resource_type, lease.resource_id),
            self._key("lease:metadata"),
            lease.lease_token, str(external_resource_id), lease.fencing_token, "external_resource_id",
        ))
        LOGGER.log(logging.INFO if bound else logging.WARNING,
                   "resource_lease_bound" if bound else "resource_lease_binding_rejected", extra={
            "resource_id": lease.resource_id, "resource_type": lease.resource_type,
            "run_id": lease.run_id, "run_item_id": lease.run_item_id,
            "attempt_id": lease.attempt_id, "worker_id": lease.worker_id,
            "fencing_token": lease.fencing_token,
        })
        return bound

    async def get(self, *, resource_type: str, resource_id: str) -> dict[str, Any] | None:
        raw = await self._client.get(self._lease_key(resource_type, resource_id))
        return json.loads(raw) if raw else None

    async def reap_expired(self, *, limit: int = 100) -> list[ExpiredResourceLease]:
        members = await self._client.eval(
            REAP, 4, self._key("lease:registry"), self._key("quota:usage"), self._key("lease:metadata"),
            self._cleanup_stream,
            max(1, min(int(limit), 1000)),
        )
        results: list[ExpiredResourceLease] = []
        for member in members or []:
            raw = member.decode() if isinstance(member, bytes) else str(member)
            payload = json.loads(raw)
            if payload:
                expired = ExpiredResourceLease.from_payload(payload)
                resource_lease_expired_total().labels(resource_type=expired.resource_type).inc()
                results.append(expired)
        return results

    async def reconcile_quota_usage(self) -> int:
        """Count both live owners and external resources awaiting cleanup."""
        return int(await self._client.eval(
            RECONCILE_QUOTA,
            2,
            self._key("lease:metadata"),
            self._key("quota:usage"),
        ))

    async def complete_cleanup(self, lease: ExpiredResourceLease) -> bool:
        """Release quarantine after a durable success, fencing stale deliveries.

        A false result is an idempotent no-op (already finalized or newer owner).
        Transport errors propagate so the delivery cannot ACK before finalization.
        """
        if lease.browser_process is not None:
            LOGGER.info("resource_cleanup_finalize_process_only",extra={"resource_id":lease.resource_id,
                "allocation_id":lease.allocation_id,"process_pid":lease.browser_process_pid})
            return False  # A process instance receipt has no allocation quota authority.
        released = bool(await self._client.eval(
            COMPLETE_CLEANUP, 3,
            self._lease_key(lease.resource_type, lease.resource_id),
            self._key("lease:metadata"), self._key("quota:usage"),
            lease.lease_token, lease.fencing_token, lease.external_resource_id or "",
            lease.allocation_id or "",
        ))
        LOGGER.info("resource_cleanup_quota_released" if released else "resource_cleanup_finalize_noop", extra={
            "resource_id": lease.resource_id, "resource_type": lease.resource_type,
            "run_id": lease.run_id, "run_item_id": lease.run_item_id,
            "attempt_id": lease.attempt_id, "fencing_token": lease.fencing_token,
        })
        return released

    async def list_cleanup_pending(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        records = await self._client.hgetall(self._key("lease:metadata"))
        result = []
        for raw in records.values():
            metadata = json.loads(raw)
            if not isinstance(metadata, dict) or metadata.get("status") != "cleanup_pending":
                continue
            lease = dict(metadata["lease"])
            if project_id and lease.get("project_id") != project_id:
                continue
            lease.pop("lease_token", None)
            lease["status"] = "cleanup_pending"
            result.append(lease)
        return sorted(result, key=lambda row: (row["resource_type"], row["resource_id"]))

    async def list_active(self, *, project_id: str | None = None) -> list[dict[str, Any]]:
        active: list[dict[str, Any]] = []
        # Original recovery metadata retains live and cleanup-pending owners,
        # including old reapers' removed expiry-index members. The lease key
        # and TTL remain the source of live payloads; reads never repair state.
        keys = await self._client.hgetall(self._key("lease:metadata"))
        for key in keys:
            key_text = key.decode() if isinstance(key, bytes) else str(key)
            if key_text in {self._key("lease:registry"), self._key("lease:metadata")}:
                continue
            raw = await self._client.get(key)
            if not raw:
                continue
            payload = json.loads(raw)
            if project_id and payload.get("project_id") != project_id:
                continue
            payload["lease_key"] = key
            payload["ttl_ms"] = await self._client.pttl(key)
            active.append(payload)
        active.sort(key=lambda item: (str(item.get("resource_type")), str(item.get("resource_id"))))
        LOGGER.debug("resource_active_leases_observed", extra={"result_count": len(active)})
        return active

    async def usage_snapshot(self) -> dict[str, int]:
        values = await self._client.hgetall(self._key("quota:usage"))
        return {str(key): int(value) for key, value in values.items()}

    async def quota_limits(self) -> dict[str, int]:
        values = await self._client.hgetall(self._key("quota:limits"))
        return {str(key): int(value) for key, value in values.items()}

    def _key(self, suffix: str) -> str:
        return f"{self._prefix}:{suffix}"

    def _lease_key(self, resource_type: str, resource_id: str) -> str:
        return self._key(f"lease:{resource_type}:{resource_id}")


def _lease_quota_fields(resource_type: str, project_id: str | None, run_id: str | None) -> list[str]:
    # A task owns an execution slot as well as its child resources. Charging
    # both to physical capacity would let a task block its own browser/Docker.
    fields = [] if resource_type == "agent" else [_quota_field("global", "all")]
    fields.append(_quota_field("resource_type", resource_type))
    for scope, identifier in (("project", project_id), ("run", run_id)):
        if identifier:
            if resource_type != "agent":
                fields.append(_quota_field(scope, identifier))
            fields.append(_quota_field(f"{scope}_resource_type", f"{identifier}:{resource_type}"))
    return fields


def _quota_field(scope: str, identifier: str) -> str:
    _validate_part(scope, "quota_scope")
    _validate_part(identifier, "quota_identifier")
    return f"{scope}:{identifier}"


def _validate_part(value: str, label: str) -> None:
    if not value or not re.fullmatch(r"[A-Za-z0-9_.:-]+", str(value)):
        raise ValueError(f"{label} contains unsupported characters")


def _optional_text(value: Any) -> str | None:
    text = str(value or "").strip()
    return text or None
