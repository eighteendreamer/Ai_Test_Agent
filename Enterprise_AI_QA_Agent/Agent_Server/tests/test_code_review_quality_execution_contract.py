"""The quality runner shares the original API/Worker execution chain."""
from contextlib import asynccontextmanager

import pytest

from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_code_review_quality_capture_cli as quality


@pytest.mark.asyncio
async def test_quality_execution_accepts_model_without_replacing_api_worker_or_capture(tmp_path, monkeypatch):
    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        assert directory == tmp_path and redis_url == "redis://127.0.0.1:1/4"
        raise RuntimeReached
        yield

    class RedisProbe:
        closed = False

        async def dbsize(self):
            return 0

        async def client_id(self):
            return 7

        async def client_list(self):
            return [{"id": 7, "db": 4}]

        async def scan_iter(self):
            for key in []:
                yield key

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
