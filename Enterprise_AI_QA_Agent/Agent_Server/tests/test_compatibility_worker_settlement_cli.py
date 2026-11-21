"""A killed compatibility Worker only settles its original formal assessment."""
from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


async def test_killed_compatibility_query_only_settles_original_assessment(
        tmp_path, current_source_release, target):
    await production_case(tmp_path, current_source_release, target, 503,
        worker_boundary="settlement_rollback")
