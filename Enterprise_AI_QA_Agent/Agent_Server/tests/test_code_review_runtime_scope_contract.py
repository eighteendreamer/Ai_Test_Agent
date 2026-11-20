"""Restricted review acceptance must call the existing production Harness."""
from contextlib import asynccontextmanager

import pytest

from tests import test_code_review_execution_cli as review
from tests import test_restricted_code_review_cli as restricted


def boundary_parameters(function):
    marks = [mark for mark in function.pytestmark
        if mark.name == "parametrize" and mark.args[0] == "boundary"]
    mark, = marks
    return tuple(mark.args[1])


@pytest.mark.parametrize("boundary", boundary_parameters(
    review.test_code_review_reads_fixed_project_and_preserves_evidence_through_production_cli))
def test_restricted_review_covers_every_original_recovery_window(boundary):
    assert boundary in boundary_parameters(
        restricted.test_independent_review_preserves_fixed_source_and_native_recovery_under_restricted_stores)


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
