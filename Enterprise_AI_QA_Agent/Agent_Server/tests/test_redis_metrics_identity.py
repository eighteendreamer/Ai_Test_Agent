"""The original collector reads via an observer without widening runtime ACL."""
from __future__ import annotations

import json
import os
from uuid import uuid4

import pytest
from redis.exceptions import NoPermissionError

from src.application.observability import metrics_collector
from src.application.observability.metrics import render, reset_registry
from src.core.config import DatabaseConfig, Settings, get_settings
from src.infrastructure.redis_task_queue import RedisTaskQueue
from tests.redis_runtime_acl import METRICS_COMMANDS, scoped_redis_runtime
from tests.test_metrics_business import samples


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1", reason="requires original local Redis and owned runtime/observer ACLs")
async def test_original_collector_uses_explicit_observer_without_runtime_slowlog_rights(tmp_path, caplog):
    reset_registry()
    prefix = "qa:test:observer:" + uuid4().hex
    observer_dir = tmp_path / "observer"
    observer_dir.mkdir()
    async with scoped_redis_runtime(tmp_path, key_patterns=(prefix + ":*",)) as runtime:
        async with scoped_redis_runtime(observer_dir, key_patterns=(prefix + ":*",),
                application_commands=METRICS_COMMANDS) as observer:
            settings = get_settings().model_copy(deep=True)
            settings.database.redis_url = runtime.url
            # Exercise original routing before the optional config field exists.
            object.__setattr__(settings.database, "redis_metrics_url", observer.url)
            settings.orchestration.redis_task_stream = prefix + ":tasks"
            settings.orchestration.agent_task_stream = prefix + ":agents"
            settings.orchestration.agent_task_v2_stream = prefix + ":agents:v2"
            settings.orchestration.redis_task_outbox_streams = prefix + ":tasks"
            settings.orchestration.redis_task_consumer_group = prefix + ":workers"
            queue = RedisTaskQueue(runtime.url, stream=prefix + ":tasks", group=prefix + ":workers")
            try:
                await queue.connect()
                await queue.enqueue({"task_id": "owned"})
                with pytest.raises(NoPermissionError):
                    await runtime.client.info("memory")
                with pytest.raises(NoPermissionError):
                    await runtime.client.slowlog_get(1)
                with pytest.raises(NoPermissionError):
                    await observer.client.set(prefix + ":forbidden", "forbidden")
                assert await observer.client.acl_whoami() == observer.username
                await metrics_collector.collect_once(settings)
                values = samples(render())
                assert values[("qa_stream_length", (("stream", queue.stream),))] == 1
                assert values[("qa_stream_pending", (("stream", queue.stream),))] == 0
                assert values[("qa_redis_used_memory_bytes", ())] > 0
                assert ("qa_redis_slowlog_entries", ()) in values
                assert not [key for key in values if key[0] == "qa_collector_errors_total"]
                assert not [record for record in caplog.records if record.message == "metrics_collect_failed"]
                (tmp_path / "collector-observer-result.json").write_text(json.dumps({
                    "runtime_info_and_slowlog_denied": True, "observer_write_denied": True,
                    "original_memory_stream_and_slowlog_metrics_present": True,
                    "collector_error_count": 0, "credentials_persisted": False}, indent=2), encoding="utf-8")
            finally:
                await queue.close()
                keys = [key async for key in runtime.admin.scan_iter(match=prefix + ":*")]
                if keys:
                    await runtime.admin.delete(*keys)
    reset_registry()


def test_observer_url_is_optional_private_repr_and_uses_original_settings_env(monkeypatch):
    assert DatabaseConfig(redis_url="redis://127.0.0.1:1/0").redis_metrics_url is None
    value = "redis://observer:owned-private-value@127.0.0.1:1/0"
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", redis_metrics_url=value)
    assert config.redis_metrics_url == value and "owned-private-value" not in repr(config)
    monkeypatch.setenv("DATABASE__REDIS_METRICS_URL", value)
    assert Settings().database.redis_metrics_url == value
    assert config.model_dump(mode="json")["redis_metrics_url"] == value


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1", reason="requires original local Redis and owned read-only ACL")
async def test_explicit_observer_permission_failure_is_visible_without_admin_fallback(tmp_path, caplog):
    reset_registry()
    prefix = "qa:test:observer-failure:" + uuid4().hex
    commands = ("xlen", "xpending", "xinfo|groups")
    async with scoped_redis_runtime(tmp_path, key_patterns=(prefix + ":*",), application_commands=commands) as observer:
        settings = get_settings().model_copy(deep=True)
        settings.database.redis_url = os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"]
        settings.database.redis_metrics_url = observer.url
        settings.orchestration.redis_task_stream = prefix + ":tasks"
        settings.orchestration.agent_task_stream = prefix + ":tasks"
        settings.orchestration.agent_task_v2_stream = prefix + ":tasks"
        settings.orchestration.redis_task_outbox_streams = ""
        settings.orchestration.redis_task_consumer_group = prefix + ":workers"
        await metrics_collector.collect_once(settings)
        values = samples(render())
        assert values[("qa_collector_errors_total", (("item", "redis_memory"),))] == 1
        assert values[("qa_collector_errors_total", (("item", "redis_slowlog"),))] == 1
        assert values[("qa_stream_length", (("stream", prefix + ":tasks"),))] == 0
        assert ("qa_redis_used_memory_bytes", ()) not in values
        errors = [record for record in caplog.records if record.message == "metrics_collect_failed"]
        assert len(errors) == 2 and all(record.error_type == "NoPermissionError" for record in errors)
        assert {record.collect_item for record in errors} == {"redis_memory", "redis_slowlog"}
        assert all(observer.password not in str(record.__dict__) for record in caplog.records)
    reset_registry()
