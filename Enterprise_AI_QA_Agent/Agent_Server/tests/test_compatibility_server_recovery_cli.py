"""A restarted production API preserves bound results and unfinished effects."""
import pytest

from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


@pytest.mark.parametrize("boundary", ["server_mode_result", "server_execution_running"])
async def test_api_hard_kill_keeps_original_mode_execution_authority(
        tmp_path, current_source_release, target, boundary):
    await production_case(tmp_path, current_source_release, target, 503, runner_boundary=boundary)
