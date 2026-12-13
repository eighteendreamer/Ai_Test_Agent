"""Real original Redis stores execute under one owned explicit ACL profile."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from uuid import uuid4

import pytest
from redis.exceptions import NoPermissionError

from src.core.config import get_settings
from src.infrastructure.redis_export_task_store import RedisExportTaskStore
from src.infrastructure.redis_hot_memory_store import RedisHotMemoryStore
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from tests.redis_runtime_acl import resource_lease_key_patterns, scoped_redis_runtime

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires the existing explicit test Redis and owned short-lived ACL users")]


@asynccontextmanager
async def ports(tmp_path):
    suffix = uuid4().hex
    prefix, session, turn, export = "qa:test:acl:" + suffix, "acl-" + suffix, "acl-" + suffix, suffix
    patterns = (prefix + ":*", "qa:session:" + session + ":*", "qa:turn:" + turn + ":*",
        "qa-agent:settings-export:" + export + ":*")
    async with scoped_redis_runtime(tmp_path, key_patterns=patterns) as identity:
        try:
            yield identity, prefix, session, turn, export
        finally:
            for pattern in patterns:
                keys = [key async for key in identity.admin.scan_iter(match=pattern)]
                if keys:
                    assert all(key.startswith(pattern[:-1]) for key in keys)
                    await identity.admin.delete(*keys)
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert identity.password.encode() not in path.read_bytes(), path.name


@pytest.mark.parametrize("reclaim_filter", [None, lambda payload: payload["task_id"] == "reclaim"])
async def test_original_stream_delivery_transfer_reclaim_and_quarantine_under_acl(tmp_path, reclaim_filter):
    async with ports(tmp_path) as (p, prefix, *_):
        queue = RedisTaskQueue(p.url, stream=prefix + ":tasks", group=prefix + ":workers",
            reclaim_filter=reclaim_filter)
        try:
            await queue.connect()
            await queue.enqueue({"task_id": "original"})
            task, = await queue.consume(consumer="first", block_ms=0)
            assert await queue.ready(task, consumer="first") and await queue.touch(task, consumer="first")
            successor = await queue.transfer(task, consumer="first", retry_count=1)
            assert successor and len(await queue.pending()) == 0
            retry, = await queue.consume(consumer="second", block_ms=0)
            assert retry.retry_count == 1 and retry.payload == task.payload
            assert await queue.ack_owned(retry, consumer="first") == 0
            assert await queue.ack_owned(retry, consumer="second") == 1
            await queue.enqueue({"task_id": "reclaim"})
            original, = await queue.consume(consumer="first", block_ms=0)
            await asyncio.sleep(.02)
            reclaimed, = await queue.reclaim(consumer="replacement", min_idle_ms=1)
            assert reclaimed.message_id == original.message_id
            assert await queue.ack_owned(reclaimed, consumer="replacement") == 1
            await p.client.xadd(queue.stream, {"payload": "invalid-json"})
            assert await queue.consume(consumer="replacement", block_ms=0) == []
            assert not await queue.pending() and await p.client.xlen(queue.stream + ":dead_letter") == 1
            assert await queue.trim_acknowledged() >= 0
        finally:
            await queue.close()


async def test_original_resource_lease_lua_acquire_renew_release_and_fence_under_acl(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            await manager.configure_quota(scope="global", identifier="all", limit=2)
            first = await manager.acquire(resource_type="docker", resource_id="owned", worker_id="first", lease_seconds=30)
            assert await manager.renew(first, lease_seconds=30)
            assert await manager.release(first)
            replacement = await manager.acquire(resource_type="docker", resource_id="owned", worker_id="replacement",
                lease_seconds=30)
            assert replacement.fencing_token > first.fencing_token
            assert not await manager.release(first)
            assert await manager.get(resource_type="docker", resource_id="owned")
            assert await manager.retire(replacement)
            assert not await manager.get(resource_type="docker", resource_id="owned")
        finally:
            await manager.close()


async def test_deployment_resource_acl_follows_configured_namespace_without_legacy_or_foreign_access(tmp_path):
    # Same namespace shape as the real restored-main configure_quota failure;
    # use a new owned UUID instead of reusing the failed Run's resource facts.
    namespace = "qa:test:lease:" + uuid4().hex
    settings = get_settings().model_copy(deep=True)
    settings.orchestration.resource_lease_namespace = namespace
    settings.orchestration.redis_task_outbox_streams = namespace + ":cleanup"
    assert settings.orchestration.cleanup_task_stream == namespace + ":cleanup"
    patterns = (*resource_lease_key_patterns(settings), settings.orchestration.cleanup_task_stream)
    async with scoped_redis_runtime(tmp_path, key_patterns=patterns) as identity:
        manager = RedisResourceLeaseManager(identity.url, key_prefix=namespace,
            cleanup_stream=settings.orchestration.cleanup_task_stream)
        try:
            await manager.connect()
            await manager.configure_quota(scope="global", identifier="all", limit=2)
            first = await manager.acquire(resource_type="agent", resource_id="owned", worker_id="first", lease_seconds=30)
            assert await manager.renew(first, lease_seconds=30)
            assert await manager.release(first)
            # DRYRUN never touches a real deployment or another namespace.
            for foreign in ("qa:quota:limits", namespace + "-foreign:quota:limits"):
                assert await identity.admin.acl_dryrun(identity.username, "HSET", foreign, "global:all", "2") != "OK"
            with pytest.raises(NoPermissionError):
                await identity.client.scan()
        finally:
            await manager.close()
            keys = [key async for key in identity.admin.scan_iter(match=namespace + ":*")]
            if keys:
                assert all(key.startswith(namespace + ":") for key in keys)
                await identity.admin.delete(*keys)


async def test_original_hot_memory_atomic_compaction_and_turn_state_under_acl(tmp_path):
    async with ports(tmp_path) as (p, _, session, turn, _):
        store = RedisHotMemoryStore(p.url, ttl_seconds=60)
        try:
            await store.connect()
            await store.append_event(session, {"type": "message"})
            await store.append_event(session, {"id": "cutoff", "type": "message"})
            await store.append_event(session, {"id": "retained", "type": "message"})
            assert await store.acquire_compaction(session, "owned", owner_id="first", lease_seconds=30)
            assert await store.mark_compaction_pending(session, key="owned", last_event_id="cutoff", owner_id="first")
            assert await store.renew_compaction(session, "owned", owner_id="first", lease_seconds=30)
            assert not await store.renew_compaction(session, "owned", owner_id="other", lease_seconds=30)
            assert await store.commit_compaction(session, key="owned", last_event_id="cutoff", owner_id="first")
            assert [row["id"] for row in await store.list_events(session)] == ["retained"]
            await store.put_turn_state(turn, {"status": "completed"})
            assert await store.get_turn_state(turn) == {"status": "completed"}
        finally:
            await store.close()


async def test_original_export_store_preserves_compressed_original_sessions_under_acl(tmp_path):
    async with ports(tmp_path) as (p, _, _, _, task_id):
        store = RedisExportTaskStore(p.url, ttl_seconds=60)
        try:
            await store.connect()
            await store.create_task(task_id, total=1)
            await store.update_progress(task_id, 1)
            original = {"id": "owned", "messages": [{"text": "原导出😀", "value": False}]}
            await store.complete_task(task_id, [original])
            assert (await store.get_task(task_id))["status"] == "done"
            assert await store.result_count(task_id) == 1
            assert [json.loads(raw) for raw in await store.read_result_batch(task_id, start=0, count=10)] == [original]
        finally:
            await store.close()


async def test_runtime_identity_denies_foreign_keys_lua_and_management(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        foreign = "qa-foreign:" + uuid4().hex
        await p.admin.set(foreign, "preserved", ex=60)
        try:
            for operation in (
                lambda: p.client.get(foreign),
                lambda: p.client.set(foreign, "forbidden"),
                lambda: p.client.eval("return redis.call('GET',KEYS[1])", 1, foreign),
                lambda: p.client.config_get("databases"),
                lambda: p.client.acl_getuser(p.username),
                lambda: p.client.keys("*"),
            ):
                with pytest.raises(NoPermissionError):
                    await operation()
            assert await p.admin.get(foreign) == "preserved"
        finally:
            await p.admin.delete(foreign)
