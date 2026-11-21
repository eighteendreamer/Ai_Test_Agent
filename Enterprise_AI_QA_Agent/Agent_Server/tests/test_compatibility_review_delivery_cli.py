"""Explicit operator selection resumes delivery, never repeats native execution."""
from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


async def test_identified_review_uses_original_result_and_reaches_formal_verdict(
        tmp_path, current_source_release, target):
    await production_case(tmp_path, current_source_release, target, 503, runner_boundary="review_delivery")
