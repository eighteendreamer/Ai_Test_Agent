"""Default collaboration through main and separate workers, with a loopback model."""
import json

import pytest

from tests.test_code_review_stream_cli import (
    pytestmark, test_code_review_provider_prefix_is_persisted_and_replayed_before_completion as run_stream,
)
from tests.test_framework_release_binding import current_source_release


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["queued_followup", "interrupting_followup"])
async def test_default_collaboration_uses_current_history_and_preserves_turn_boundaries(
    tmp_path, current_source_release, monkeypatch, control,
):
    await run_stream(tmp_path, current_source_release, monkeypatch, control, mode_key="default")
    observation = json.loads((tmp_path / "stream-cleanup.json").read_bytes())
    saved = json.loads((tmp_path / "postgres-finally.json").read_bytes())
    assert saved["postgres_approval_table"] == []
    jobs = saved["postgres_tool_job_table"]
    assert len(jobs) == 2 and len({job["call_id"] for job in jobs}) == 2
    assert len({job["session_id"] for job in jobs}) == 1
    for job in jobs:
        assert job["tool_key"] == "session-history" and job["status"] == "completed"
        assert job["input_payload"] == {"action": "count_sessions", "scope": "current_session"}
        assert job["output_payload"]["scope"] == "current_session"
        assert job["output_payload"]["session_count"] == 1
    followup = json.loads((tmp_path / "review-followup-evidence.json").read_bytes())
    assert followup["mode_key"] == "default" and followup["agent"] == "coordinator"
    assert followup["original_turn"] != followup["future_turn"]
    assert {job["turn_id"] for job in jobs} == {followup["original_turn"], followup["future_turn"]}
    assert observation["sessions"] == 1 and observation["bindings"] == 2
    assert followup["model_calls"] == 4 and followup["current_input_count"] == 1
    assert followup["original_phases"] == ["completed", "completed" if control == "queued_followup" else "unknown"]
    assert observation["removed_objects"] == (16 if control == "queued_followup" else 13)
