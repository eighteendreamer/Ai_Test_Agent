"""Real framework progress must reach the existing durable Session stream."""
from __future__ import annotations

import asyncio
import json
import logging

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, AIMessageChunk, HumanMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatGenerationChunk, ChatResult

from src.application.deep_agents import DeepAgentRuntimeAdapter, DeepAgentRuntimeError
from src.application.deep_agents import DeepAgentRuntimeRequest
from src.application.model_adapters.official_chat_model_factory import OfficialChatModelFactory
from src.application.runtime.runtime_service import RuntimeService
from src.application.sessions.session_service import SessionService
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.registry.tools import ToolRegistry
from src.runtime.control import RuntimeControlRegistry
from src.runtime.store import ContinuationLeaseLostError, InMemorySessionStore
from src.schemas.model_config import ModelCapabilities
from tests.test_deep_agent_runtime_adapter import _ModelRuntimeStub, _runtime_request, _runtime_session
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider


FIRST = "首片🙂e\u0301"
LAST = "，完成。"


@pytest.mark.asyncio
@pytest.mark.parametrize("cognitive", [False, True])
async def test_framework_first_delta_is_durable_before_provider_completion(tmp_path, cognitive):
    entered, release, first_commit = asyncio.Event(), asyncio.Event(), asyncio.Event()

    class GatedModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "gated-framework-stream"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, *args, **kwargs):
            raise AssertionError("The graph must use the asynchronous model")

        async def _agenerate(self, messages, **kwargs):
            entered.set()
            await release.wait()
            return ChatResult(generations=[ChatGeneration(message=AIMessage(content=FIRST + LAST))])

        async def _astream(self, messages, **kwargs):
            entered.set()
            yield ChatGenerationChunk(message=AIMessageChunk(content=FIRST, id="live-answer"))
            await release.wait()
            yield ChatGenerationChunk(message=AIMessageChunk(content=LAST, id="live-answer"))

    class ObservedStore(InMemorySessionStore):
        async def append_event(self, session_id, event, **fence):
            result = await super().append_event(session_id, event, **fence)
            if event.type == "assistant.stream.delta":
                first_commit.set()
            return result

    async def resolve(_key):
        return GatedModel()

    runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(), tool_runtime_service=object(),
        tool_registry=ToolRegistry(), runtime_control=RuntimeControlRegistry(),
        deep_agent_runtime_adapter=DeepAgentRuntimeAdapter(model_resolver=resolve), deep_agent_enabled=True,
        deep_agent_pilot_mode_keys=["code_review"], deep_agent_read_only_filesystem_enabled=cognitive,
        deep_agent_cognitive_subagents_enabled=cognitive)
    session = _runtime_session("stream-session")
    request = _runtime_request(session.id, "stream-turn")
    request.context = {"project_root": str(tmp_path)}
    store = ObservedStore()
    await store.save_session(session)
    service = SessionService(store, object(), object(), object())
    stream = service._build_stream_chunk_handler(session.id, request.turn_id, "answer-stream")
    execution = asyncio.create_task(stream.run(runtime.execute_turn, session, request, on_model_chunk=stream))
    committed = asyncio.create_task(first_commit.wait())
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait({execution, committed}, timeout=1, return_when=asyncio.FIRST_COMPLETED)
        if execution.done():
            await execution
        assert first_commit.is_set(), "No durable delta while the model is still blocked before completion"
        assert not release.is_set() and not execution.done()
        events = await store.list_events(session.id)
        assert [event.type for event in events] == ["assistant.stream.started", "assistant.stream.delta"]
        assert events[-1].payload["delta"] == FIRST
    finally:
        release.set()
        committed.cancel()
        await asyncio.gather(committed, return_exceptions=True)
        result = await asyncio.wait_for(execution, 10)
    assert result.output_text == FIRST + LAST
    events = await store.list_events(session.id)
    assert "".join(event.payload["delta"] for event in events if event.type == "assistant.stream.delta") == FIRST + LAST
    assert len([event for event in events if event.type == "assistant.stream.started"]) == 1
    assert {(event.payload["turn_id"], event.payload["message_id"]) for event in events} == {(request.turn_id, "answer-stream")}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_graph_event_observer_preserves_explicit_non_streaming_capability(transport, caplog):
    received = []

    async def receive(text):
        received.append(text)

    with _provider(transport) as (url, requests):
        with caplog.at_level(logging.INFO, logger="src.application.model_adapters.official_chat_model_factory"):
            model = OfficialChatModelFactory(timeout_seconds=5).build_model(
                _config(transport, url, capabilities=ModelCapabilities(streaming=False)), "local-fixture-marker")
        record, = [record for record in caplog.records if record.message == "official_chat_model_created"]
        ContextFilter().filter(record)
        assert json.loads(ContextFormatter(LOG_FORMAT).format(record).split(" diagnostics=", 1)[1]) == {"streaming_enabled": False}

        async def resolve(key):
            return model

        result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
            session_id="non-stream", turn_id="non-stream-turn", trace_id="non-stream-trace", model_key="fixture",
            system_prompt="Return one answer.", messages=[{"role": "user", "content": "inspect"}],
            on_model_chunk=receive))
        assert len(requests) == 1
        if transport == "google_gemini_generate_content":
            assert ":streamGenerateContent" not in requests[0]["path"]
        else:
            assert not requests[0]["body"].get("stream", False), "SDK event observation overrode streaming=False"
        assert result.output_text == "fixture answer" and received == []


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_enabled_streaming_transfers_real_sdk_text_without_final_duplication(transport):
    received = []

    async def receive(text):
        received.append(text)

    with _provider(transport) as (url, requests):
        model = OfficialChatModelFactory(timeout_seconds=5).build_model(_config(transport, url), "local-fixture-marker")

        async def resolve(key):
            return model

        result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
            session_id="enabled-stream", turn_id="enabled-turn", trace_id="trace", model_key="fixture",
            system_prompt="Return one answer.", messages=[{"role": "user", "content": "inspect"}], on_model_chunk=receive))
        assert len(requests) == 1 and received
        assert "".join(received) == result.output_text == "fixture answer"
        if transport == "google_gemini_generate_content":
            assert ":streamGenerateContent" in requests[0]["path"]
        else:
            assert requests[0]["body"]["stream"] is True


@pytest.mark.asyncio
async def test_root_stream_excludes_child_internal_reasoning_and_tool_arguments(tmp_path, monkeypatch):
    from deepagents import create_deep_agent
    from langchain.agents.middleware import AgentMiddleware
    from langchain.agents.middleware.internal_call_transformer import internal_call_metadata

    received, branches = [], []
    internal = False

    class Model(BaseChatModel):
        @property
        def _llm_type(self):
            return "branching-stream-fixture"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, *args, **kwargs):
            raise AssertionError("Only the actual async SDK stream may execute")

        async def _astream(self, messages, **kwargs):
            if messages[-1].content == "INTERNAL_SUMMARY_FIXTURE":
                branches.append("internal")
                yield ChatGenerationChunk(message=AIMessageChunk(content="PRIVATE_INTERNAL_SUMMARY", id="internal"))
            elif "bounded code-review evidence researcher" in str(messages[0].content):
                branches.append("child")
                yield ChatGenerationChunk(message=AIMessageChunk(content="PRIVATE_CHILD_TEXT", id="child"))
            elif any(isinstance(message, ToolMessage) for message in messages):
                branches.append("root-answer")
                yield ChatGenerationChunk(message=AIMessageChunk(id="root-answer", content=[
                    {"type": "thinking", "thinking": "PRIVATE_REASONING", "index": 0}]))
                yield ChatGenerationChunk(message=AIMessageChunk(id="root-answer", content=[
                    {"type": "text", "text": FIRST, "index": 1}]))
                yield ChatGenerationChunk(message=AIMessageChunk(id="root-answer", content=[
                    {"type": "text", "text": LAST, "index": 1}]))
            else:
                branches.append("root-delegate")
                yield ChatGenerationChunk(message=AIMessageChunk(content="", id="root-delegate", tool_call_chunks=[{
                    "name": "task", "args": json.dumps({"description": "PRIVATE_TOOL_ARGUMENT",
                        "subagent_type": "code-review-researcher"}), "id": "delegate", "index": 0}]))

    class InternalModelCall(AgentMiddleware):
        async def awrap_model_call(self, request, handler):
            nonlocal internal
            if not internal:
                internal = True
                await request.model.ainvoke([HumanMessage(content="INTERNAL_SUMMARY_FIXTURE")],
                    config={"metadata": internal_call_metadata()})
            return await handler(request)

    def factory(**kwargs):
        return create_deep_agent(**{**kwargs, "middleware": [*kwargs["middleware"], InternalModelCall()]})

    async def resolve(key):
        return Model()

    async def receive(text):
        received.append(text)

    adapter = DeepAgentRuntimeAdapter(model_resolver=resolve)
    monkeypatch.setattr(adapter, "_resolve_factory", lambda: factory)
    result = await adapter.execute(DeepAgentRuntimeRequest(session_id="branches", turn_id="branch-turn", trace_id="trace",
        model_key="fixture", system_prompt="Delegate then answer.", messages=[{"role": "user", "content": "inspect"}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True,
        cognitive_subagents_enabled=True, on_model_chunk=receive))
    assert branches == ["internal", "root-delegate", "child", "root-answer"]
    assert received == [FIRST, LAST] and result.output_text == FIRST + LAST
    native = json.dumps(result.framework_messages)
    assert "PRIVATE_REASONING" in native and "PRIVATE_CHILD_TEXT" in native and "PRIVATE_TOOL_ARGUMENT" in native
    assert [event["type"] for event in result.subagent_events] == ["started", "completed"]


def blocking_stream_model(entered, release, closed):
    class Model(BaseChatModel):
        @property
        def _llm_type(self):
            return "cancellable-stream-fixture"

        def bind_tools(self, tools, **kwargs):
            return self

        def _generate(self, *args, **kwargs):
            raise AssertionError("Only the asynchronous stream may execute")

        async def _astream(self, messages, **kwargs):
            try:
                entered.set()
                yield ChatGenerationChunk(message=AIMessageChunk(content=FIRST, id="blocked-answer"))
                await release.wait()
                yield ChatGenerationChunk(message=AIMessageChunk(content=LAST, id="blocked-answer"))
            finally:
                closed.set()

    return Model()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure_kind", ["persistence", "owner", "cancel"])
async def test_stream_callback_failure_or_cancellation_closes_the_sdk(failure_kind):
    entered, release, closed, callback = (asyncio.Event() for _ in range(4))
    error = (ContinuationLeaseLostError("captured stream owner lost") if failure_kind == "owner"
        else ConnectionError("captured stream persistence failed"))

    async def resolve(key):
        return blocking_stream_model(entered, release, closed)

    async def receive(text):
        assert text == FIRST
        callback.set()
        if failure_kind == "cancel":
            await asyncio.Event().wait()
        raise error

    execution = asyncio.create_task(DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="failed-stream", turn_id="failed-stream-turn", trace_id="trace", model_key="fixture",
        system_prompt="Stream one answer.", messages=[{"role": "user", "content": "inspect"}], on_model_chunk=receive)))
    try:
        await asyncio.wait_for(callback.wait(), 5)
        if failure_kind == "cancel":
            execution.cancel()
            with pytest.raises(asyncio.CancelledError):
                await execution
        elif failure_kind == "owner":
            with pytest.raises(ContinuationLeaseLostError) as caught:
                await execution
            assert caught.value is error
        else:
            with pytest.raises(DeepAgentRuntimeError) as caught:
                await execution
            assert caught.value.__cause__ is error
        await asyncio.wait_for(closed.wait(), 1)
        assert entered.is_set() and not release.is_set()
    finally:
        release.set()
        execution.cancel()
        await asyncio.gather(execution, return_exceptions=True)
