"""Observe one owned logical resource through the original authenticated API."""
from __future__ import annotations

import hashlib
import json
from uuid import uuid4

import pytest
from redis.exceptions import NoPermissionError

from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.resource_lease_manager import ExpiredResourceLease, RedisResourceLeaseManager


async def observe_owned_resource_api(client, settings, project_id, directory, phase, *, namespace="qa"):
    resource_id = "occupancy-" + uuid4().hex
    stream = settings.orchestration.agent_task_stream + ":" + resource_id
    queue = RedisTaskQueue(settings.database.redis_url, stream=stream, group=stream + ":workers", retention_seconds=0)
    manager = RedisResourceLeaseManager(settings.database.redis_url, cleanup_stream=stream, key_prefix=namespace)
    lease, task, retired, finalized = None, None, False, False
    snapshots = {}

    async def get():
        response = await client.get("/resource-occupancy", params={"project_id": project_id})
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["project_id"] == project_id
        assert all(row.get("project_id") == project_id for row in [*body["leases"], *body["cleanup_pending"]])
        if lease is not None:
            assert lease.lease_token not in response.text
        for row in [*body["leases"], *body["cleanup_pending"]]:
            assert not {"lease_token", "lease_key", "cleanup_stream", "fencing_token", "task_id"}.intersection(row)
        return body

    async def original_digest():
        key = namespace + ":lease:agent:" + resource_id
        values = {"lease": await manager._client.get(key),
            "metadata": await manager._client.hget(namespace + ":lease:metadata", key),
            "quota": await manager._client.hget(namespace + ":quota:usage", "project_resource_type:" + project_id + ":agent"),
            "owned_deliveries": await manager._client.xrange(stream), "owned_pending": await queue.pending()}
        return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()

    try:
        await manager.connect()
        await queue.connect()
        with pytest.raises(NoPermissionError):
            await manager._client.scan(match=namespace + ":lease:*")
        baseline = await get()
        lease = await manager.acquire(resource_type="agent", resource_id=resource_id, worker_id="occupancy-probe",
            project_id=project_id, session_id="logical-" + resource_id, lease_seconds=60)
        # A logical fixture reference only: no browser/container is created or
        # stopped, so completing its owned cleanup proves the query contract.
        assert await manager.bind(lease, "owned-logical-reference-" + resource_id)
        before = await original_digest()
        active = await get()
        assert await original_digest() == before
        assert active["active_count"] == baseline["active_count"] + 1
        assert active["cleanup_pending_count"] == baseline["cleanup_pending_count"]
        item, = [row for row in active["leases"] if row["resource_id"] == resource_id]
        assert item["resource_type"] == "agent" and item["ttl_ms"] > 0
        assert active["by_type"].get("agent", 0) == baseline["by_type"].get("agent", 0) + 1
        snapshots["active"] = active
        assert await manager.retire(lease)
        retired = True
        before = await original_digest()
        pending = await get()
        assert await original_digest() == before
        assert pending["active_count"] == baseline["active_count"]
        assert pending["cleanup_pending_count"] == baseline["cleanup_pending_count"] + 1
        item, = [row for row in pending["cleanup_pending"] if row["resource_id"] == resource_id]
        assert item["status"] == "cleanup_pending" and item["session_id"] == "logical-" + resource_id
        snapshots["pending"] = pending
        task, = await queue.consume(consumer="occupancy-probe", block_ms=0)
        original = ExpiredResourceLease.from_payload(task.payload)
        assert original.resource_id == resource_id and original.lease_token == lease.lease_token
        finalized = await manager.complete_cleanup(original)
        assert finalized and await queue.ack_owned(task, consumer="occupancy-probe") == 1
        final = await get()
        assert final["active_count"] == baseline["active_count"]
        assert final["cleanup_pending_count"] == baseline["cleanup_pending_count"]
        assert not [row for row in [*final["leases"], *final["cleanup_pending"]] if row["resource_id"] == resource_id]
        snapshots["final"] = final
        (directory / (phase + "-original-resource-api.json")).write_text(json.dumps({
            "project_id": project_id, "resource_id": resource_id, "states": snapshots,
            "runtime_scan_denied": True, "owned_original_reads_unchanged": True,
            "owned_cleanup_delivered_and_finalized": True, "external_resource_effect": "logical fixture only",
            "credential_or_lease_capability_persisted": False}, indent=2), encoding="utf-8")
    finally:
        if lease is not None and not finalized:
            if not retired:
                assert await manager.retire(lease)
            if task is None:
                task, = await queue.consume(consumer="occupancy-probe", block_ms=0)
            assert await manager.complete_cleanup(ExpiredResourceLease.from_payload(task.payload))
            assert await queue.ack_owned(task, consumer="occupancy-probe") == 1
        if queue._client is not None:
            await queue._client.delete(stream, stream + ":dead_letter")
        await queue.close()
        await manager.close()
