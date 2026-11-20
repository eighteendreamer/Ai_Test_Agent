"""Preserve the observed pre-task API failure through real owned cleanup."""
from contextlib import asynccontextmanager
import json
import os

import pytest
from redis.asyncio import Redis

from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from tests import test_controlled_case_execution_cli as formal
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires original isolated stores, explicit Redis and owned API process")


@pytest.mark.asyncio
async def test_original_api_startup_failure_survives_cleanup_before_initial_task(
    tmp_path, current_source_release, monkeypatch,
):
    # Exact first exception from f624-default-redis-restore. Inject only the
    # readiness failure; original runtime, API process and cleanup remain real.
    original = AssertionError("production API did not finish lifespan; see preserved stderr")
    observed = {}

    async def fail_readiness(client, api):
        assert api.poll() is None
        observed["readiness_reached"] = True
        raise original

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        async with isolated_runtime(directory, redis_url=redis_url) as resources:
            observed["settings"], observed["processes"] = resources[:2]
            yield resources

    monkeypatch.setattr(formal, "wait_api", fail_readiness)
    with pytest.raises(AssertionError) as failure:
        await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
            tmp_path, current_source_release, "complete", None, runtime_factory=runtime)
    assert failure.value is original
    assert observed["readiness_reached"]
    settings, processes = observed["settings"], observed["processes"]
    assert all(child.poll() is not None for child, *_ in processes.children)
    async with Redis.from_url(settings.database.redis_url) as redis:
        assert not await redis.exists(settings.orchestration.agent_task_v2_stream,
            settings.orchestration.agent_task_v2_stream + ":dead_letter")
    with postgres_connect(get_settings()) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_database WHERE datname=%s", (settings.database.postgres_database,))
        assert cur.fetchone() is None
    assert not list(tmp_path.glob("model-*-request.json"))
    (tmp_path / "startup-cleanup-evidence.json").write_text(json.dumps({
        "original_startup_failure_preserved": True, "initial_task_not_created": True,
        "owned_api_stopped": True, "owned_v2_keys_removed": True, "owned_database_removed": True,
        "model_requests": 0, "readiness_failure_injected": True}, indent=2), encoding="utf-8")
