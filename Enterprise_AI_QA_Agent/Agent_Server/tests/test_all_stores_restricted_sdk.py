"""Same original installed SDK workload also uses a non-admin Redis identity."""
from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import json
import os

import pytest
from redis.exceptions import NoPermissionError

from src.infrastructure.redis_task_queue import RedisTaskQueue
from tests.redis_runtime_acl import METRICS_COMMANDS, scoped_redis_runtime
from tests.test_ai_stream_main_composition_live import committed_sdk_release
from tests.test_execution_worker_cli import Processes, isolated_runtime
from tests.test_preinitialized_full_runtime import (
    test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries as run_prepared_entries,
)
from tests.test_restricted_installed_sdk import (
    test_independent_original_sdk_workload_combines_restricted_pg_mysql_and_scoped_objects as run_installed_sdk,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases
from tests.test_metrics_core import parse_samples
from tests.resource_occupancy_acceptance import observe_owned_resource_api


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires original authorized isolated runtime and temporary Redis ACL identity")


@asynccontextmanager
async def restricted_redis_runtime(directory, *, processes_factory=Processes):
    async with isolated_runtime(directory, processes_factory=processes_factory) as original:
        settings, processes, _, objects, owned = original
        original_url = settings.database.redis_url
        original_metrics_url = settings.database.redis_metrics_url
        stream_prefix = settings.orchestration.redis_task_stream.rsplit(":", 1)[0]
        # Runtime resource quotas/leases and session memory use the existing
        # deployment-wide namespaces. This is not a tenant-isolation claim.
        patterns = (stream_prefix + ":*", "qa:lease:*", "qa:fencing:*", "qa:quota:limits", "qa:quota:usage",
            "qa:cleanup:inventory_deliveries", settings.orchestration.cleanup_task_stream,
            "qa:session:*", "qa:turn:*")
        observer_dir = directory / "redis-observer"
        observer_dir.mkdir()
        async with scoped_redis_runtime(directory, key_patterns=patterns) as identity, scoped_redis_runtime(
                observer_dir, key_patterns=(stream_prefix + ":*",), application_commands=METRICS_COMMANDS) as observer:
            settings.database.redis_url = identity.url
            settings.database.redis_metrics_url = observer.url
            queue = RedisTaskQueue(identity.url, stream=settings.orchestration.redis_task_stream,
                group=settings.orchestration.redis_task_consumer_group)
            try:
                await queue.connect()
                assert await queue._client.acl_whoami() == identity.username
                assert await observer.client.acl_whoami() == observer.username != identity.username
                with pytest.raises(NoPermissionError):
                    await identity.client.info("memory")
                with pytest.raises(NoPermissionError):
                    await observer.client.set(stream_prefix + ":observer-forbidden", "denied")
                yield settings, processes, queue, objects, owned
                assert await identity.client.acl_whoami() == identity.username
                foreign = "qa-foreign:outside:" + identity.username
                for action in (lambda: identity.client.get(foreign), lambda: identity.client.set(foreign, "denied")):
                    with pytest.raises(NoPermissionError):
                        await action()
                (directory / "redis-full-runtime-result.json").write_text(json.dumps({
                    "runtime_username": identity.username, "original_queue_uses_restricted_identity": True,
                    "observer_username": observer.username, "separate_read_only_observer": True,
                    "runtime_info_denied": True, "observer_write_denied": True,
                    "foreign_get_put_denied": True, "deployment_key_patterns": list(patterns),
                    "deployment_shared_resource_and_memory_namespace": True,
                    "tenant_or_cross_host_isolation_proven": False, "credentials_persisted": False}, indent=2),
                    encoding="utf-8")
            finally:
                await processes.close()
                await queue.close()
                settings.database.redis_url = original_url
                settings.database.redis_metrics_url = original_metrics_url
        # Original fixture cleanup uses its unchanged admin URL only after all
        # runtime clients stop and this owned account is deleted.
        for path in directory.rglob("*"):
            if path.is_file():
                content = path.read_bytes()
                assert identity.password.encode() not in content and observer.password.encode() not in content, path.name


@pytest.mark.asyncio
async def test_original_prepared_main_and_both_worker_entries_use_runtime_acl(tmp_path, committed_sdk_release):
    await run_prepared_entries(tmp_path, committed_sdk_release, runtime_factory=restricted_redis_runtime)
    result = json.loads((tmp_path / "redis-full-runtime-result.json").read_bytes())
    assert result["original_queue_uses_restricted_identity"] and result["foreign_get_put_denied"]
    cleanup = json.loads((tmp_path / "redis-runtime-cleanup.json").read_bytes())
    assert cleanup["owned_acl_user_removed"] and cleanup["original_admin_acl_unchanged"]


@pytest.mark.asyncio
@pytest.mark.skipif(any(os.getenv(name) != "1" for name in ("RUN_OFFLINE_RELEASE_INSTALL", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires two original hash-locked independent installs and scoped object storage")
async def test_independent_original_sdk_combines_all_four_restricted_stores(tmp_path, scoped_installed_releases):
    observed = {}
    runtime = {}

    @asynccontextmanager
    async def context(directory, *, processes_factory=Processes):
        async with restricted_redis_runtime(directory, processes_factory=processes_factory) as values:
            runtime["settings"] = values[0]
            yield values

    async def metrics(client, phase, sends, phases):
        deadline = asyncio.get_running_loop().time() + 45
        while True:
            response = await client.get(f"http://127.0.0.1:{client.base_url.port}/metrics")
            assert response.status_code == 200, response.text
            text = response.text
            values = parse_samples(text)
            assert not [(labels, value) for name, labels, value in values
                if name == "qa_collector_errors_total" and value != 0]
            if any(name == "qa_redis_used_memory_bytes" and value > 0 for name, _, value in values):
                break
            assert asyncio.get_running_loop().time() < deadline, "Original API collector did not publish Redis metrics"
            await asyncio.sleep(.25)
        names = {name for name, _, _ in values}
        assert {"qa_redis_slowlog_entries", "qa_redis_slowlog_max_duration_microseconds", "qa_stream_length"} <= names
        assert len(sends) == len(phases) == 6
        (tmp_path / (phase + "-original-api-metrics.txt")).write_text(text, encoding="utf-8")
        projects = await client.get("/projects")
        assert projects.status_code == 200, projects.text
        project, = projects.json()["items"]
        await observe_owned_resource_api(client, runtime["settings"], project["id"], tmp_path, phase)
        observed[phase] = {"original_api_memory_stream_slowlog_metrics_present": True, "collector_errors": 0}

    await run_installed_sdk(tmp_path, scoped_installed_releases, runtime_context=context,
        metrics_probe=metrics)
    result = json.loads((tmp_path / "combined-restricted-sdk-result.json").read_bytes())
    redis = json.loads((tmp_path / "redis-full-runtime-result.json").read_bytes())
    assert result["application_policy_delta_checked"] and result["verified_original_objects"]
    assert redis["original_queue_uses_restricted_identity"] and redis["foreign_get_put_denied"]
    assert redis["separate_read_only_observer"] and redis["runtime_info_denied"] and redis["observer_write_denied"]
    assert set(observed) == {"completed", "replayed"}
    assert not [line for line in (tmp_path / "sdk-main-api.stderr").read_text(encoding="utf-8").splitlines()
        if "metrics_collect_failed" in line]
    cleanup = json.loads((tmp_path / "redis-runtime-cleanup.json").read_bytes())
    assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
    observer_cleanup = json.loads((tmp_path / "redis-observer" / "redis-runtime-cleanup.json").read_bytes())
    assert observer_cleanup["owned_acl_user_removed"] and observer_cleanup["fresh_authentication_revoked"]
    (tmp_path / "all-stores-restricted-sdk-result.json").write_text(json.dumps({
        "release": result["reference"], "original_pg_mysql_s3_acceptance_preserved": True,
        "redis_runtime_identity_verified": True, "redis_owned_identity_revoked": True,
        "separate_read_only_observer_verified": True, "observer_owned_identity_revoked": True,
        "original_api_metrics": observed, "collector_permission_failures": 0,
        "original_resource_api_active_pending_and_finalized": True,
        "shared_deployment_resource_namespace": True, "tenant_isolation_proven": False,
        "real_supplier_or_cross_host_acceptance_proven": False, "credentials_persisted": False}, indent=2),
        encoding="utf-8")
