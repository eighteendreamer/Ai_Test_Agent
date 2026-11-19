"""Resource views use the existing lease index under the original runtime ACL."""
from __future__ import annotations

import json
import os
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest
from redis.exceptions import NoPermissionError

from src.api.routes.resource_occupancy import router
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from tests.test_redis_scoped_runtime import ports
from tests.resource_occupancy_acceptance import observe_owned_resource_api


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires existing authorized Redis and the owned runtime ACL identity")]


async def original_keys(client, prefix):
    return {key: (await client.dump(key)).hex()
        async for key in client.scan_iter(match=prefix + ":*")}


async def test_original_active_view_uses_index_and_preserves_live_ttl_payload_under_runtime_acl(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            first = await manager.acquire(resource_type="browser", resource_id="first", worker_id="original",
                project_id="one", session_id="session-one", lease_seconds=60)
            other = await manager.acquire(resource_type="docker", resource_id="other", worker_id="original",
                project_id="two", session_id="session-two", lease_seconds=60)
            assert await manager.bind(first, "owned-browser-reference")
            # Index scores schedule expiry work; the real lease key/TTL decides
            # liveness. A stale missing key and an old score cannot invent or
            # hide a live owner, and a read must not repair these originals.
            await p.admin.zadd(prefix + ":lease:registry", {
                prefix + ":lease:browser:first": 0, prefix + ":lease:docker:gone": 1})
            await p.admin.hset(prefix + ":lease:metadata", prefix + ":lease:docker:gone",
                json.dumps(["global:all", "resource_type:docker"]))
            before = await original_keys(p.admin, prefix)
            with pytest.raises(NoPermissionError):
                await p.client.scan(match=prefix + ":*")
            active = await manager.list_active()
            assert [(row["resource_type"], row["resource_id"]) for row in active] == [
                ("browser", "first"), ("docker", "other")]
            for row, lease in zip(active, (first, other)):
                assert row["lease_token"] == lease.lease_token and row["fencing_token"] == lease.fencing_token
                assert 0 < row["ttl_ms"] <= 60_000
                assert row["lease_key"] == prefix + ":lease:" + lease.resource_type + ":" + lease.resource_id
            assert active[0]["external_resource_id"] == "owned-browser-reference"
            only_one = await manager.list_active(project_id="one")
            assert [row["resource_id"] for row in only_one] == ["first"]
            assert await manager.list_active(project_id="missing") == []
            assert await original_keys(p.admin, prefix) == before
            (tmp_path / "indexed-active-result.json").write_text(json.dumps({
                "live_owner_count": len(active), "project_filtered_count": len(only_one),
                "scan_denied": True, "missing_key_not_reported": True, "old_index_score_does_not_hide_live_owner": True,
                "all_original_key_bytes_preserved": True, "owner_payload_and_ttl_retained": True,
                "credentials_persisted": False}, indent=2), encoding="utf-8")
        finally:
            await manager.close()


async def test_original_occupancy_http_tracks_active_and_cleanup_under_runtime_acl(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            first = await manager.acquire(resource_type="browser", resource_id="first", worker_id="original",
                project_id="one", session_id="session-one", lease_seconds=60)
            await manager.acquire(resource_type="docker", resource_id="other", worker_id="original",
                project_id="two", session_id="session-two", lease_seconds=60)
            assert await manager.bind(first, "owned-browser-reference")
            app = FastAPI()
            app.state.resource_lease_manager = manager
            app.include_router(router, prefix="/api/v1")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned") as client:
                before = await original_keys(p.admin, prefix)
                response = await client.get("/api/v1/resource-occupancy?project_id=one")
                assert response.status_code == 200, response.text
                active = response.json()
                assert active["active_count"] == 1 and active["cleanup_pending_count"] == 0
                assert active["by_type"] == {"browser": 1} and active["quota_usage"]["project:one"] == 1
                assert active["leases"][0]["session_id"] == "session-one"
                assert not {"lease_token", "lease_key", "cleanup_stream", "fencing_token"}.intersection(active["leases"][0])
                assert first.lease_token not in response.text
                assert await original_keys(p.admin, prefix) == before
                assert await manager.retire(first)
                retired_before = await original_keys(p.admin, prefix)
                response = await client.get("/api/v1/resource-occupancy?project_id=one")
                assert response.status_code == 200, response.text
                pending = response.json()
                assert pending["active_count"] == 0 and pending["cleanup_pending_count"] == 1
                assert pending["quota_usage"]["project:one"] == 1
                assert pending["cleanup_pending"][0]["session_id"] == "session-one"
                assert first.lease_token not in response.text and "task_cleanup_" not in response.text
                assert await original_keys(p.admin, prefix) == retired_before
                (tmp_path / "resource-http-acl-result.json").write_text(json.dumps({
                    "active": active, "pending": pending, "runtime_scan_denied": True,
                    "active_and_pending_reads_preserve_original_bytes": True}, indent=2), encoding="utf-8")
        finally:
            await manager.close()


@pytest.mark.parametrize("metadata_shape", ["current", "original_quota_array"])
async def test_live_owner_survives_original_early_reaper_registry_removal(tmp_path, metadata_shape):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            lease = await manager.acquire(resource_type="browser", resource_id="legacy-live", worker_id="old",
                project_id="original-project", lease_seconds=60)
            key = prefix + ":lease:browser:legacy-live"
            # 336471aef/714f57aaf CLAIM removed due registry candidates before
            # checking EXISTS, leaving a live key and its original metadata.
            assert await p.admin.zrem(prefix + ":lease:registry", key) == 1
            assert await p.admin.exists(key)
            assert await p.admin.hget(prefix + ":lease:metadata", key)
            if metadata_shape == "original_quota_array":
                await p.admin.hset(prefix + ":lease:metadata", key,
                    json.dumps(["global:all", "resource_type:browser", "project:original-project"]))
            before = await original_keys(p.admin, prefix)
            rows = await manager.list_active(project_id="original-project")
            assert len(rows) == 1 and rows[0]["lease_token"] == lease.lease_token
            assert rows[0]["fencing_token"] == lease.fencing_token and rows[0]["ttl_ms"] > 0
            assert await original_keys(p.admin, prefix) == before
            (tmp_path / "historical-owner-observation.json").write_text(json.dumps({
                "original_live_owner_reported_without_registry_member": True,
                "original_metadata_and_key_bytes_unchanged": True,
                "same_runtime_acl_without_scan": True}, indent=2), encoding="utf-8")
        finally:
            await manager.close()


async def test_metadata_read_failure_is_http_unavailable_not_empty_or_admin_retry(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            await manager.acquire(resource_type="browser", resource_id="original", worker_id="original", lease_seconds=60)
            metadata = prefix + ":lease:metadata"
            original = await p.admin.get(prefix + ":lease:browser:original")
            await p.admin.delete(metadata)
            await p.admin.set(metadata, "wrong-type-visible-failure")
            before = await original_keys(p.admin, prefix)
            app = FastAPI()
            app.state.resource_lease_manager = manager
            app.include_router(router, prefix="/api/v1")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned") as client:
                response = await client.get("/api/v1/resource-occupancy")
                assert response.status_code == 503 and "active_count" not in response.json()
            assert await p.admin.get(prefix + ":lease:browser:original") == original
            assert await original_keys(p.admin, prefix) == before
        finally:
            await manager.close()


async def test_deployment_resource_probe_keeps_original_route_and_cleans_only_owned_lease(tmp_path):
    async with ports(tmp_path) as (p, prefix, *_):
        manager = RedisResourceLeaseManager(p.url, key_prefix=prefix, cleanup_stream=prefix + ":cleanup")
        try:
            await manager.connect()
            settings = SimpleNamespace(database=SimpleNamespace(redis_url=p.url),
                orchestration=SimpleNamespace(agent_task_stream=prefix + ":agents"))
            app = FastAPI()
            app.state.resource_lease_manager = manager
            app.include_router(router, prefix="/api/v1")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned/api/v1/") as client:
                await observe_owned_resource_api(client, settings, "owned-project", tmp_path, "probe", namespace=prefix)
            evidence = json.loads((tmp_path / "probe-original-resource-api.json").read_bytes())
            assert evidence["runtime_scan_denied"] and evidence["owned_original_reads_unchanged"]
            assert evidence["owned_cleanup_delivered_and_finalized"]
            assert not await manager.list_active() and not await manager.list_cleanup_pending()
            assert await manager.usage_snapshot() == {}
            assert not [key async for key in p.admin.scan_iter(match=prefix + ":agents:*")]
        finally:
            await manager.close()
