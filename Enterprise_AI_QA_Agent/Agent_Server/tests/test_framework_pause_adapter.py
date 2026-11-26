from __future__ import annotations

from contextlib import nullcontext

import pytest
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage
from langchain_core.tools import tool
from langgraph.checkpoint.memory import InMemorySaver
from pydantic import PrivateAttr

from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest


class PauseProbe:
    def __init__(self, requested: bool = False):
        self.requested = requested
        self.reason = "pause at a graph boundary"

    async def __call__(self) -> tuple[bool, str]:
        return self.requested, self.reason


class CountedModel(FakeMessagesListChatModel):
    _calls: int = PrivateAttr(default=0)
    _after_invoke = PrivateAttr(default=None)

    def __init__(self, *, responses, after_invoke=None):
        super().__init__(responses=responses)
        self._calls = 0
        self._after_invoke = after_invoke

    @property
    def calls(self):
        return self._calls

    def bind_tools(self, tools, **kwargs):
        return self

    async def ainvoke(self, input, config=None, **kwargs):
        self._calls += 1
        response = await super().ainvoke(input, config=config, **kwargs)
        if self._after_invoke is not None:
            self._after_invoke()
        return response


def _pause_interrupt(result, *, boundary):
    assert result.interrupts == []
    pause = result.metadata["native_pause"]
    assert pause["schema_version"] == 1
    assert pause["interrupt_id"]
    assert pause["turn_id"] == "turn-pause"
    assert pause["reason"] == "pause at a graph boundary"
    assert pause["checkpoint_id"]
    assert pause["boundary"] == boundary
    return pause


async def _run(model, saver, probe, *, business_tools=None, resume=None, stream=False):
    async def resolve(_key):
        return model

    async def on_chunk(_text):
        return None

    adapter = DeepAgentRuntimeAdapter(
        model_resolver=resolve,
        checkpointer_factory=lambda: nullcontext(saver),
    )
    return await adapter.execute(
        DeepAgentRuntimeRequest(
            session_id="session-pause",
            turn_id="turn-pause",
            trace_id="trace-pause",
            model_key="fake-pause-model",
            system_prompt="Complete the requested work.",
            messages=[{"role": "user", "content": "Run the requested work."}],
            business_tools=list(business_tools or []),
            pause_probe=probe,
            resume=resume,
            on_model_chunk=on_chunk if stream else None,
        )
    )


@pytest.mark.asyncio
async def test_native_pause_before_first_model_call_resumes_without_replaying_work():
    probe = PauseProbe(requested=True)
    model = CountedModel(responses=[AIMessage(content="finished")])
    saver = InMemorySaver()

    paused = await _run(model, saver, probe)

    pause = _pause_interrupt(paused, boundary="before_model")
    assert model.calls == 0
    probe.requested = False
    resumed = await _run(
        model,
        saver,
        probe,
        resume={pause["interrupt_id"]: pause["resume_value"]},
    )
    assert resumed.output_text == "finished"
    assert model.calls == 1


@pytest.mark.asyncio
async def test_native_pause_after_model_checkpoint_preserves_tool_call_without_running_it():
    probe = PauseProbe()
    tool_calls = []

    @tool
    async def inspect_value(value: str) -> str:
        """Return one deterministic test value."""
        tool_calls.append(value)
        return value

    model = CountedModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "inspect_value", "args": {"value": "once"},
                "id": "inspect-once", "type": "tool_call"}]),
            AIMessage(content="finished"),
        ],
        after_invoke=lambda: setattr(probe, "requested", model.calls == 1),
    )
    saver = InMemorySaver()

    paused = await _run(model, saver, probe, business_tools=[inspect_value], stream=True)

    pause = _pause_interrupt(paused, boundary="after_model")
    assert model.calls == 1
    assert tool_calls == []
    assert paused.messages[-1]["tool_calls"][0]["id"] == "inspect-once"
    probe.requested = False
    resumed = await _run(
        model,
        saver,
        probe,
        business_tools=[inspect_value],
        resume={pause["interrupt_id"]: pause["resume_value"]},
        stream=True,
    )
    assert resumed.output_text == "finished"
    assert model.calls == 2
    assert tool_calls == ["once"]


@pytest.mark.asyncio
async def test_native_pause_after_tool_checkpoint_does_not_repeat_completed_tool():
    probe = PauseProbe()
    tool_calls = []

    @tool
    async def inspect_value(value: str) -> str:
        """Return one deterministic test value."""
        tool_calls.append(value)
        probe.requested = True
        return value

    model = CountedModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "inspect_value", "args": {"value": "once"},
                "id": "inspect-once", "type": "tool_call"}]),
            AIMessage(content="finished"),
        ]
    )
    saver = InMemorySaver()

    paused = await _run(model, saver, probe, business_tools=[inspect_value])

    pause = _pause_interrupt(paused, boundary="before_model")
    assert model.calls == 1
    assert tool_calls == ["once"]
    assert paused.messages[-1]["tool_call_id"] == "inspect-once"
    probe.requested = False
    resumed = await _run(
        model,
        saver,
        probe,
        business_tools=[inspect_value],
        resume={pause["interrupt_id"]: pause["resume_value"]},
    )
    assert resumed.output_text == "finished"
    assert model.calls == 2
    assert tool_calls == ["once"]


@pytest.mark.asyncio
async def test_new_adapter_instance_resumes_the_same_native_pause_checkpoint_without_replaying_tool():
    session_id, turn_id = "session-pause", "turn-pause"
    probe = PauseProbe()
    tool_calls = []

    @tool
    async def inspect_value(value: str) -> str:
        """Return one deterministic test value."""
        tool_calls.append(value)
        return value

    model = CountedModel(
        responses=[
            AIMessage(content="", tool_calls=[{"name": "inspect_value", "args": {"value": "once"},
                "id": "inspect-once", "type": "tool_call"}]),
            AIMessage(content="finished"),
        ],
        after_invoke=lambda: setattr(probe, "requested", model.calls == 1),
    )
    saver = InMemorySaver()

    async def resolve(_key):
        return model

    def new_adapter():
        return DeepAgentRuntimeAdapter(model_resolver=resolve, checkpointer_factory=lambda: nullcontext(saver))

    async def execute(*, resume=None):
        return await new_adapter().execute(DeepAgentRuntimeRequest(
            session_id=session_id,
            turn_id=turn_id,
            trace_id="trace-pause",
            model_key="fake-pause-model",
            system_prompt="Complete the requested work.",
            messages=[{"role": "user", "content": "Run the requested work."}],
            business_tools=[inspect_value],
            pause_probe=probe,
            resume=resume,
        ))

    paused = await execute()
    pause = _pause_interrupt(paused, boundary="after_model")
    assert model.calls == 1
    assert tool_calls == []

    probe.requested = False
    resumed = await execute(resume={pause["interrupt_id"]: pause["resume_value"]})

    assert resumed.output_text == "finished"
    assert model.calls == 2
    assert tool_calls == ["once"]
