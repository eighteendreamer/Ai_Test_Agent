"""The §514 real failed summary must never project its historical answer."""
from copy import deepcopy
import json
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage, messages_from_dict, messages_to_dict

from src.application.deep_agents.native_terminal import require_closed_native_messages
from src.application.deep_agents.result_projection import DeepAgentRuntimeError, project_deep_agent_result
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.test_framework_checkpoint_fencing import harness, checkpoint_harness, config, start


def original_messages():
    fixture = json.loads((Path(__file__).parent / "fixtures" / "summary_resume_false_completion_514.json").read_text(encoding="utf-8"))
    assert fixture["source_sha256"] == "298c456f1539f3d42756f2344e2f426cb756571b3a8842ec1d6c409e73448d20"
    messages = messages_from_dict(fixture["messages"])
    assert messages_to_dict(messages) == fixture["messages"]
    assert [item.type for item in messages] == ["human", "ai", "human"]
    assert messages[1].text == fixture["incorrect_output"] == "old fixture answer"
    return messages


@pytest.mark.parametrize("native_proof", [None, {"scope": "native_graph_terminal_only"}])
def test_real_failed_summary_cannot_project_historical_assistant(native_proof):
    values = {"messages": original_messages()}
    before = deepcopy(values)
    with pytest.raises(DeepAgentRuntimeError, match="no assistant message"):
        project_deep_agent_result(values, stage="DA-E1", subagent_events=[], native_terminal=native_proof)
    assert values == before


def test_native_protocol_rejects_a_user_message_without_a_following_assistant():
    messages = original_messages()
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="current user"):
        require_closed_native_messages(messages)


@pytest.mark.parametrize("content", ["", " ", [], [{"type": "text", "text": ""}]])
def test_empty_current_assistant_does_not_fall_back_to_history(content):
    messages = [*original_messages(), AIMessage(id="current-empty", content=content)]
    with pytest.raises(DeepAgentRuntimeError, match="no assistant message"):
        project_deep_agent_result({"messages": messages}, stage="DA-E1", subagent_events=[])


@pytest.mark.parametrize("content", ["current answer", [{"type": "text", "text": "current answer"}]])
def test_current_reply_preserves_every_original_message(content):
    messages = [*original_messages(), AIMessage(id="current-answer", content=content,
        additional_kwargs={"signature": "original-current-signature"})]
    original = deepcopy(messages)
    require_closed_native_messages(messages)
    projected = project_deep_agent_result({"messages": messages}, stage="DA-E1", subagent_events=[])
    assert projected.output_text == "current answer"
    assert projected.framework_messages == messages_to_dict(original)
    assert messages == original


@pytest.mark.asyncio
async def test_original_message_sample_cannot_gain_a_native_terminal_proof(checkpoint_harness):
    from langgraph.graph import END, START, MessagesState, StateGraph
    from src.application.deep_agents.native_terminal import collect_native_terminal

    h = checkpoint_harness
    await start(h)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        builder = StateGraph(MessagesState)
        builder.add_node("retain_original", lambda state: {})
        builder.add_edge(START, "retain_original")
        builder.add_edge("retain_original", END)
        graph = builder.compile(checkpointer=saver)
        messages = original_messages()
        returned = await graph.ainvoke({"messages": messages}, config(h), durability="sync")
        before = await saver.aget_tuple(config(h))
        state = await graph.aget_state(config(h))
        assert not state.next and not state.tasks and not state.interrupts
        assert messages_to_dict(returned["messages"]) == messages_to_dict(messages)
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="current user"):
            await collect_native_terminal(graph, saver, config(h), returned_values=returned)
        assert await saver.aget_tuple(config(h)) == before
