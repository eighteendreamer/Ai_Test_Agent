"""Execution identity against actual pinned SDK writes, without external services."""
from types import SimpleNamespace

import pytest
from deepagents import create_deep_agent
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from src.application.deep_agents.native_interrupts import executing_tool_identity, executing_tool_task
from src.application.model_adapters.tool_adapter import LangChainToolAdapter
from src.schemas.agent import ToolDescriptor
from src.schemas.framework_native_task import child_execution_identity_from_native


class PositionModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class ObservedMemorySaver(InMemorySaver):
    def __init__(self):
        super().__init__()
        self.observed_writes = []

    def put_writes(self, config, writes, task_id, task_path=""):
        self.observed_writes.append((
            config["configurable"].get("checkpoint_ns", ""), task_id, task_path, list(writes)))
        return super().put_writes(config, writes, task_id, task_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_executing_position_matches_actual_sdk_checkpoint_writes(nested):
    binding = SimpleNamespace(thread_id="sdk-position-thread", fingerprint="a" * 64)
    positions = []

    async def invoke(descriptor, runtime, arguments):
        identity = executing_tool_identity(binding, runtime, descriptor.key, arguments)
        positions.append(executing_tool_task(binding, runtime, identity))
        return "observed"

    descriptor = ToolDescriptor(key="inspect_value", name="Inspect", category="test",
        description="Read a fixed test value", input_schema={"type": "object",
            "properties": {"value": {"type": "string"}}, "required": ["value"]})
    tools = LangChainToolAdapter().to_governed_tools([descriptor], invoke=invoke)
    saver = ObservedMemorySaver()
    graph = create_deep_agent(model=PositionModel(responses=[
        AIMessage(id="sdk-source", content="", tool_calls=[
            {"name": "inspect_value", "args": {"value": "sample"}, "id": "sdk-call"}]),
        AIMessage(id="sdk-final", content="finished")]), tools=tools, checkpointer=saver)
    if nested:
        parent = StateGraph(MessagesState)
        parent.add_node("review", graph)
        parent.add_edge(START, "review")
        parent.add_edge("review", END)
        graph = parent.compile(checkpointer=saver)
    result = await graph.ainvoke({"messages": [("user", "inspect")]},
        {"configurable": {"thread_id": binding.thread_id}}, durability="sync")
    position, = positions
    writes = [row for row in saver.observed_writes if row[1] == position.graph_task_id
        and any(channel == "messages" and isinstance(value, list)
            and any(isinstance(message, ToolMessage) for message in value) for channel, value in row[3])]
    assert writes, "The captured execution task did not persist its own ToolMessage"
    assert {(row[0], row[2]) for row in writes} == {
        (position.checkpoint_namespace, position.task_path)}
    assert position.source_message_id == "sdk-source" and position.tool_call_id == "sdk-call"
    assert bool(position.checkpoint_namespace) is nested
    child = child_execution_identity_from_native(position,
        thread_id=binding.thread_id, binding_fingerprint=binding.fingerprint)
    assert (child is not None) is nested
    if child:
        assert child.task_path == position.task_path
    assert result["messages"][-1].content == "finished"
