"""A continuous v2 Worker observes a running native operation without authority."""
from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


async def test_persistent_worker_observes_running_native_without_settling_it(
        tmp_path, current_source_release, target):
    await production_case(tmp_path, current_source_release, target, 503,
        runner_boundary="running_query_persistent")
