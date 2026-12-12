"""Rules2 selection survives original approval projection and independent recovery."""
import pytest

from src.schemas.framework_graph_input import parse_graph_input_asset
from tests.test_framework_approval_graph_input import (
    prepared_approval_runtime, harness, checkpoint_harness, projection_harness,
    fresh_runtime_harness, test_approval_result_before_finalization_is_read_only_reproducible as original_read,
    test_original_approval_worker_hard_kill_recovers_only_original_projections as original_kill,
)


rules_formats = pytest.mark.parametrize(("prepared_approval_runtime", "expected_stage"), [
    pytest.param({"verification_rules_version": 2, "tool_key": "api-tester", "legacy_pause": True},
        31, id="stage31"),
    pytest.param({"verification_rules_version": 2, "tool_key": "api-tester"}, 32, id="stage32"),
], indirect=["prepared_approval_runtime"])


def original_rules(h, expected_stage):
    stage = h.stages.get(h.initial_task_id, h.session_id)
    graph = parse_graph_input_asset(stage.source_manifest["graph_input_asset"])
    preparation = graph.runtime_preparation.initial_state["context_bundle"]["framework_verification_preparation"]
    assert preparation["schema_version"] == preparation["rules_version"] == 2
    assert graph.feature_flags["verification_projection_version"] == 2
    if expected_stage == 31:
        assert "framework_pause_version" not in graph.feature_flags
    else:
        assert graph.feature_flags["framework_pause_version"] == 1
    assert graph.required_message_stage_version == stage.schema_version == expected_stage
    return preparation


@pytest.mark.asyncio
@rules_formats
async def test_v2_approval_original_result_reconstructs_read_only_without_changing_rules(
        prepared_approval_runtime, expected_stage, monkeypatch):
    h = prepared_approval_runtime
    preparation = original_rules(h, expected_stage)
    await original_read(h, "approved", monkeypatch)
    assert original_rules(h, expected_stage) == preparation


@pytest.mark.asyncio
@rules_formats
@pytest.mark.parametrize("point", ["after_asset", "after_application_commit"])
async def test_v2_approval_independent_worker_kill_keeps_original_verification(
        prepared_approval_runtime, expected_stage, point):
    h = prepared_approval_runtime
    preparation = original_rules(h, expected_stage)
    await original_kill(h, point, None)
    assert original_rules(h, expected_stage) == preparation
    asset = h.stages.get(h.initial_task_id, h.session_id).source_manifest["runtime_result_asset"]
    assert len(asset["verification_results"]) == 2
    assert all(result["status"] == "passed" for result in asset["verification_results"])
