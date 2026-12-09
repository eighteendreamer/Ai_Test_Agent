from types import SimpleNamespace

import pytest

from src.runtime.framework_message_recovery import _pending_model_purpose_is_bound


def call(*, purpose, phase="completed", branch="root", source_ids=("message-1",),
         source_hash="a" * 64, settled_id="response-id"):
    return SimpleNamespace(
        intent=SimpleNamespace(purpose=purpose, branch_id=branch,
            summary_source_message_ids=source_ids, summary_source_sha256=source_hash),
        phase=phase,
        settled_response_id=settled_id,
    )


def test_exact_completed_summary_producer_can_join_native_continuation():
    selected = call(purpose="summary")
    assert _pending_model_purpose_is_bound(
        selected, SimpleNamespace(completed_model_call=selected))


@pytest.mark.parametrize("candidate,selected", [
    (call(purpose="summary"), call(purpose="summary", source_ids=("different-message",))),
    (call(purpose="summary", source_ids=None), None),
    (call(purpose="summary", source_hash=None), None),
    (call(purpose="summary", branch="subagent"), None),
    (call(purpose="summary", settled_id=None), None),
])
def test_unselected_or_unproven_non_agent_position_is_rejected(candidate, selected):
    assert not _pending_model_purpose_is_bound(
        candidate, SimpleNamespace(completed_model_call=selected))


def test_normal_root_agent_position_remains_supported():
    assert _pending_model_purpose_is_bound(
        call(purpose="agent", source_ids=None, source_hash=None),
        SimpleNamespace(completed_model_call=None),
    )
