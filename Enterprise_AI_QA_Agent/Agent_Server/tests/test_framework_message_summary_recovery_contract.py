from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.runtime.framework_message_recovery import _pending_model_purpose_is_bound


def repeated_summary():
    from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

    summary = HumanMessage(content="earlier review", additional_kwargs={"lc_source": "summarization"})
    messages = [HumanMessage(id="old", content="review"), AIMessage(id="answer", content="previous"),
        HumanMessage(id="current", content="inspect"),
        AIMessage(id="request", content="", tool_calls=[{"id": "call", "name": "inspect", "args": {}}]),
        ToolMessage(id="result", content="done", tool_call_id="call")]
    return {"messages": messages, "_summarization_event": {
        "cutoff_index": 2, "summary_message": summary, "file_path": "/history/one"}}


def test_repeated_summary_binds_original_prefix_and_exact_anonymous_sdk_summary():
    from langchain_core.messages import messages_to_dict
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_summary import summary_source_proof, require_summary_source_proof

    state = repeated_summary()
    original = deepcopy(state)
    summary = state["_summarization_event"]["summary_message"]
    ids, digest, version = summary_source_proof([summary, state["messages"][2]], state)
    assert version == 2
    assert ids == ["old", "answer", "current"]
    require_summary_source_proof(state, ids, digest, version)
    with pytest.raises(ValueError):
        require_summary_source_proof(state, ids, digest, None)
    assert summary.id is None and state == original
    direct = state["messages"][2:]
    assert summary_source_proof(direct, state) == (
        ["current", "request", "result"], approval_value_hash(messages_to_dict(direct)), None)
    require_summary_source_proof(state, *summary_source_proof(direct, state))


@pytest.mark.parametrize("changed", ["duplicate", "empty", "reordered", "invalid_event"])
def test_summary_proof_rejects_ambiguous_sources_and_invalid_events(changed):
    from src.schemas.framework_summary import summary_source_proof, require_summary_source_proof

    state = repeated_summary()
    event = state["_summarization_event"]
    first = event["summary_message"]
    messages = state["messages"]
    proof = summary_source_proof([first, *messages[2:]], state)
    with pytest.raises(ValueError):
        if changed == "duplicate":
            summary_source_proof([messages[2], messages[2]], state)
        elif changed == "empty":
            first.id = ""
            summary_source_proof([first, messages[2]], state)
        else:
            if changed == "reordered":
                messages[2], messages[3] = messages[3], messages[2]
            else:
                event["summary_message"] = None
            require_summary_source_proof(state, *proof)


@pytest.mark.parametrize("changed", ["summary", "prefix", "tail", "cutoff", "file", "missing", "order"])
def test_repeated_summary_rejects_checkpoint_or_source_drift(changed):
    from src.schemas.framework_summary import summary_source_proof, require_summary_source_proof

    state = repeated_summary()
    event = state["_summarization_event"]
    ids, digest, version = summary_source_proof([event["summary_message"], state["messages"][2]], state)
    if changed == "summary":
        event["summary_message"].content = "different"
    elif changed in {"prefix", "tail"}:
        state["messages"][0 if changed == "prefix" else 2].content = "different"
    elif changed == "cutoff":
        event["cutoff_index"] = 1
    elif changed == "file":
        event["file_path"] = "/history/other"
    elif changed == "missing":
        del state["_summarization_event"]
    else:
        ids[:2] = reversed(ids[:2])
    with pytest.raises(ValueError):
        require_summary_source_proof(state, ids, digest, version)


@pytest.mark.parametrize("changed", ["missing", "forged", "later", "ordinary"])
def test_only_exact_previous_summary_may_lack_an_id(changed):
    from langchain_core.messages import HumanMessage
    from src.schemas.framework_summary import summary_source_proof

    state = repeated_summary()
    first = deepcopy(state["_summarization_event"]["summary_message"])
    rows = [first, state["messages"][2]]
    if changed == "missing":
        del state["_summarization_event"]
    elif changed == "forged":
        first.content = "untrusted"
    elif changed == "later":
        rows.reverse()
    else:
        rows[0] = HumanMessage(content=first.content)
    with pytest.raises(ValueError):
        summary_source_proof(rows, state)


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


def test_settled_checkpoint_summary_is_history_without_becoming_the_selected_response():
    previous = call(purpose="summary", settled_id=None)
    selected = call(purpose="summary", source_ids=("message-1", "message-2"))
    for current in (None, selected):
        pending = SimpleNamespace(completed_model_call=current)
        assert _pending_model_purpose_is_bound(previous, pending, checkpoint_calls=(previous,))
        assert not _pending_model_purpose_is_bound(previous, pending, checkpoint_calls=(selected,))
        assert pending.completed_model_call is current


@pytest.mark.parametrize("change", [
    {"source_ids": None}, {"source_hash": None}, {"branch": "subagent"}, {"phase": "unknown"},
])
def test_checkpoint_membership_alone_never_grants_summary_authority(change):
    previous = call(purpose="summary", **change)
    assert not _pending_model_purpose_is_bound(previous, SimpleNamespace(completed_model_call=None),
        checkpoint_calls=(previous,))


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
