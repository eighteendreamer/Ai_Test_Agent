"""Unknown production execution stays review even after its original finish."""
from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


async def test_killed_runner_cannot_replay_or_acknowledge_a_running_native_request(
        tmp_path, current_source_release, target):
    await production_case(tmp_path, current_source_release, target, 503, runner_boundary="execution_running")
