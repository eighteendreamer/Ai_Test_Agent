"""A real Worker may observe running work but cannot promote its output."""
from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


async def test_worker_settles_only_original_running_observation_before_late_delivery(
        tmp_path, current_source_release, target):
    await production_case(tmp_path, current_source_release, target, 503, runner_boundary="running_query")
