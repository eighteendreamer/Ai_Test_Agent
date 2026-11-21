"""Hard-killed real Runner CLI must reconcile committed native API evidence."""
import pytest

from tests.test_compatibility_controlled_worker_cli import (
    pytestmark, current_source_release, target,
    test_production_compatibility_uses_original_workers_runner_and_read_only_query as production_case,
)


@pytest.mark.parametrize("boundary", ["mode_result", "artifact_upload", "report"])
async def test_hard_killed_runner_reuses_original_production_api_evidence(
        tmp_path, current_source_release, target, boundary):
    await production_case(tmp_path, current_source_release, target, 503, runner_boundary=boundary)
