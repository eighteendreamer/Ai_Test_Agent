"""Restricted formal-case acceptance must reuse the original complete chain."""
from contextlib import asynccontextmanager

import pytest

from tests import test_controlled_case_execution_cli as formal


@pytest.mark.asyncio
async def test_formal_case_accepts_owned_runtime_without_replacing_api_or_workers(tmp_path):
    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        assert directory == tmp_path and redis_url
        raise RuntimeReached
        yield

    with pytest.raises(RuntimeReached):
        await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
            tmp_path, (), "complete", None, runtime_factory=runtime,
            object_bucket="owned-formal-bucket", worker_stream="qa:test:owned:formal:v2",
            stream_observer_url="redis://127.0.0.1:1/0")
