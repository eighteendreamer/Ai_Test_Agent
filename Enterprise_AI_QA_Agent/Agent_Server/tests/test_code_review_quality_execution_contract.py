"""The quality runner shares the original API/Worker execution chain."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_code_review_quality_capture_cli as quality


@pytest.mark.asyncio
@pytest.mark.parametrize("late_key", [None, b"qa:tasks:cleanup", b"qa:session:other:events"])
async def test_quality_execution_accepts_model_without_replacing_api_worker_or_capture(tmp_path, monkeypatch, late_key):
    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        assert directory == tmp_path and redis_url == "redis://127.0.0.1:1/4"
        if late_key is not None:
            probe.keys.add(late_key)
        raise RuntimeReached
        yield

    class RedisProbe:
        closed = False
        keys = set()

        async def dbsize(self):
            return len(self.keys)

        async def client_id(self):
            return 7

        async def client_list(self):
            return [{"id": 7, "db": 4}]

        async def scan_iter(self):
            for key in self.keys:
                yield key

        async def delete(self, *keys):
            self.keys.difference_update(keys)

        async def aclose(self):
            self.closed = True

        connection_pool = type("Pool", (), {"connection_kwargs": {"db": 4}})()

    probe = RedisProbe()
    monkeypatch.setattr(quality.Redis, "from_url", lambda url: probe)
    monkeypatch.setattr(quality, "isolated_runtime", runtime)
    monkeypatch.setenv("QA_ISOLATED_RUNTIME_REDIS_URL", "redis://127.0.0.1:1/4")
    model = ModelConfigUpdateRequest(model_name="operator-selected", provider="openai",
        transport="openai_chat_completions", base_url="https://provider.invalid/v1")
    with pytest.raises(RuntimeReached):
        await quality.execute_frozen_review_case(tmp_path, (), case_index=0,
            model_payload=model, capture_kind="external_capture", provider_scope="operator declaration")
    assert probe.closed
    assert probe.keys == ({late_key} if late_key else set())


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
async def test_quality_cleanup_uses_owned_session_queue_and_settled_counters_only(active):
    suffix = "b" * 16
    namespace = "qa:test:lease:" + suffix
    settings = SimpleNamespace(database=SimpleNamespace(postgres_database="up_execution_cli_" + suffix),
        orchestration=SimpleNamespace(resource_lease_namespace=namespace))
    stream = "qa:test:quality-test:quality:v2"
    owned = {stream, stream + ":dead_letter", "qa:session:ours:events",
        namespace + ":quota:limits", namespace + ":fencing:agent"}
    other = {"qa:session:other:events", "qa:tasks:cleanup", "qa:test:other:quality:v2"}
    keys = owned | other

    class Client:
        async def exists(self, *names):
            return len(keys.intersection(names))

        async def hgetall(self, key):
            assert key == namespace + ":quota:usage"
            return {b"agent": b"1"} if active else {}

        async def delete(self, *names):
            assert set(names) == owned
            keys.difference_update(names)

    if active:
        with pytest.raises(AssertionError, match="unsettled"):
            await quality.remove_quality_redis_state(Client(), settings, stream, ["ours"])
        assert keys == owned | other
    else:
        assert await quality.remove_quality_redis_state(Client(), settings, stream, ["ours"]) == sorted(owned)
        assert keys == other
