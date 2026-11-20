"""Restricted review acceptance must call the existing production Harness."""
from contextlib import asynccontextmanager

import pytest

from tests import test_code_review_execution_cli as review


@pytest.mark.asyncio
async def test_review_harness_accepts_owned_runtime_without_replacing_execution(tmp_path, monkeypatch):
    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory):
        assert directory == tmp_path
        raise RuntimeReached
        yield

    with pytest.raises(RuntimeReached):
        await review.test_code_review_reads_fixed_project_and_preserves_evidence_through_production_cli(
            tmp_path, (), monkeypatch, "complete", runtime_factory=runtime,
            maintenance_settings=object(), object_bucket="owned-review-bucket")
