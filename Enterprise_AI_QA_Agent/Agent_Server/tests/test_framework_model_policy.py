from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import asyncio
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage, messages_to_dict
from langchain_core.tools import tool
from langchain_core.utils.function_calling import convert_to_openai_tool

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeError, DeepAgentRuntimeRequest
from src.application.models.framework_model_call_policy import canonical_model_input
from src.application.models.model_runtime_service import ModelRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import framework_owner_scope
from src.runtime.postgres_framework_model_calls import FrameworkModelBudgetExceeded, FrameworkModelRecoveryRequired, PostgresFrameworkModelCalls
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.model_config import ModelInvocationParameters
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _tool_reply
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload


def test_graph_branch_lineage_preserves_nested_parent_namespace():
    from src.application.models.framework_model_call_policy import graph_branch_lineage

    first, first_parent = graph_branch_lineage(
        branch_name="code-review-researcher", checkpoint_namespace="root|task:child")
    nested, nested_parent = graph_branch_lineage(
        branch_name="code-review-researcher", checkpoint_namespace="root|task:child|task:nested")

    assert first != nested
    assert first_parent == "root"
    assert nested_parent is not None and nested_parent.startswith("nested-parent-")


@pytest.mark.parametrize(("checkpoint_namespace", "task_id", "expected"), [
    ("model:root-task", "root-task", ""),
    ("tools:root-task|model:child-task", "child-task", "tools:root-task"),
    ("tools:root-task|tools:child-task|model:nested-task", "nested-task",
        "tools:root-task|tools:child-task"),
])
def test_model_task_checkpoint_writes_are_stored_at_owning_graph_namespace(
        checkpoint_namespace, task_id, expected):
    from src.application.models.framework_model_call_policy import graph_model_checkpoint_namespace

    assert graph_model_checkpoint_namespace(
        checkpoint_namespace=checkpoint_namespace, task_id=task_id) == expected


@pytest.mark.parametrize(("checkpoint_namespace", "task_id"), [
    ("tools:root-task|model:other-task", "child-task"),
    ("tools:root-task|model:child-task", ""),
    ("tools:root-task||model:child-task", "child-task"),
])
def test_model_task_checkpoint_namespace_rejects_inexact_position(checkpoint_namespace, task_id):
    from src.application.models.framework_model_call_policy import graph_model_checkpoint_namespace

    with pytest.raises(ValueError, match="native namespace|exact model task identity"):
        graph_model_checkpoint_namespace(checkpoint_namespace=checkpoint_namespace, task_id=task_id)


@asynccontextmanager
async def governed(h, config, *, begin_execution=True, binding_overrides=None, project_id=None, **limits):
    from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy, model_config_fingerprint

    h.calls = PostgresFrameworkModelCalls(h.settings)
    await h.calls.initialize()
    fingerprint = model_config_fingerprint(config)
    h.binding = make_binding(h.session_id, f"turn-{uuid4().hex}", model_config_fingerprint=fingerprint,
        **(binding_overrides or {}))
    command = make_command(h, h.binding).model_copy(update={"project_id": project_id})
    task = await h.tasks.submit_v2(command, make_payload(), make_message(h, h.binding),
        idempotency_key=uuid4().hex)
    h.owner = await h.tasks.claim(task.id, worker_id="governed-model", expected_binding=h.binding)
    if begin_execution:
        await h.tasks.begin(h.owner, resource_id="model-policy-test", fencing_token=1)
        await h.tasks.renew_framework_execution(h.owner, 120)
    budget_version = limits.get("budget_version", 1)
    await h.calls.freeze(h.owner.runtime_owner, FrameworkModelBudget(
        schema_version=budget_version,
        max_calls=limits.get("max_calls", 8), max_tokens=limits.get("max_tokens", 500_000),
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        model_config_fingerprints={config.key: fingerprint},
        model_configurations={config.key: ModelInvocationParameters.from_configuration(config)} if budget_version > 1 else None))

    class Registry:
        current = config

        def get_runtime_config(self, key):
            assert key == config.key
            return self.current

    h.registry = Registry()
    h.models = ModelRuntimeService(h.registry, h.settings)
    h.policy = FrameworkModelCallPolicy(calls=h.calls, model_config_resolver=h.models.get_model_config)
    h.settings.deep_agents.checkpoint_schema = f"model_policy_{uuid4().hex}"
    h.provider = DeepAgentCheckpointProvider(h.settings)
    h.adapter = DeepAgentRuntimeAdapter(model_resolver=h.models.resolve_langchain_chat_model,
        checkpointer_factory=h.provider.open, model_call_policy=h.policy)
    h.request = DeepAgentRuntimeRequest(session_id=h.session_id, turn_id=h.binding.turn_id,
        trace_id="policy-trace", model_key=config.key, system_prompt="Review the supplied fixture.",
        messages=[{"role": "user", "content": "fixture request"}],
        checkpoint_namespace=h.binding.checkpoint_namespace)
    try:
        yield h
    finally:
        await h.provider.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")
            cur.execute(f"DROP TABLE {h.calls.uploads_table}")
            cur.execute(f"DROP TABLE {h.calls.calls_table}")
            cur.execute(f"DROP TABLE {h.calls.budgets_table}")


async def execute(h, request=None):
    with framework_owner_scope(h.owner.runtime_owner):
        return await h.adapter.execute(request or h.request)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("streaming", [False, True])
async def test_actual_official_deep_agent_request_reserves_and_settles(harness, transport, streaming, tmp_path):
    with _provider(transport) as (url, requests):
        async with governed(harness, _config(transport, url)) as h:
            request = replace(h.request, read_only_filesystem_enabled=streaming,
                cognitive_subagents_enabled=streaming, context={"project_root": str(tmp_path)})
            result = await execute(h, request)
            assert result.output_text == "fixture answer" and len(requests) == 1
            snapshot = await h.calls.snapshot(h.binding)
            assert snapshot.reserved_calls == 1 and snapshot.actual_tokens == snapshot.charged_tokens == 10
            material = result.metadata.get("root_model_budget")
            assert material is not None, "Native completion loses its original root budget before the application result asset"
            from src.application.models.framework_model_budget_projection import read_model_budget_material
            original = read_model_budget_material(h.binding, material)
            assert original == snapshot
            call, = snapshot.calls
            assert call.phase == "completed" and call.intent.transport == transport
            assert call.intent.purpose == "agent" and call.intent.branch_id == "root"
            assert call.intent.reserved_output_tokens == 512 and call.intent.reserved_input_tokens > 0
            assert "fixture request" not in call.model_dump_json()
            if transport == "google_gemini_generate_content":
                assert (":streamGenerateContent" in requests[0]["path"]) is streaming
            else:
                assert bool(requests[0]["body"].get("stream")) is streaming


@pytest.mark.asyncio
async def test_budget_rejection_happens_before_sdk_http(harness):
    with _provider("openai_chat_completions") as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url), max_tokens=1) as h:
            with pytest.raises(DeepAgentRuntimeError, match="budget"):
                await execute(h)
            assert requests == [] and (await h.calls.snapshot(h.binding)).reserved_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("budget_version", [2, 3])
async def test_frozen_graph_input_budget_keeps_full_audit_but_charges_only_new_wire_rule(
        harness, transport, budget_version):
    @tool
    def inspect_source(path: str) -> str:
        """Read a synthetic source file."""
        return "synthetic file"

    source_artifact = {"application_only": "not-visible-on-model-wire:" + "x" * 24_000}
    with _provider(transport, first_reply=_tool_reply(transport)) as (url, requests):
        async with governed(harness, _config(transport, url), max_tokens=15_000,
                budget_version=budget_version) as h:
            model = await h.models.resolve_langchain_chat_model(h.request.model_key)
            bound = model.bind_tools([inspect_source])
            tools = [convert_to_openai_tool(inspect_source)]
            inputs = lambda messages: {"messages": messages_to_dict(messages), "tools": tools, "options": {},
                "configuration_fingerprint": h.binding.model_config_fingerprint}

            async def send(messages, position):
                execution = SimpleNamespace(task_id=position, thread_id=h.binding.thread_id, checkpoint_ns="")
                return await h.policy.invoke(owner=h.owner.runtime_owner, model=model, model_key=h.request.model_key,
                    execution_info=execution, branch_name=None, purpose="agent", messages=messages, tools=tools,
                    options={}, send=lambda: bound.ainvoke(messages))

            user = HumanMessage(content="Inspect the synthetic source.")
            initial = await send([user], "invoke-original")
            [call] = initial.tool_calls
            original_tool = ToolMessage(content="Model-visible result", tool_call_id=call["id"],
                name=call["name"], artifact=source_artifact)
            messages = [user, initial, original_tool]
            archived = canonical_model_input(inputs(messages))
            visible = canonical_model_input(inputs([user, initial, original_tool.model_copy(update={"artifact": None})]))
            assert len(visible) + 1024 + 512 + 10 < 15_000 < len(archived) + 1024 + 512 + 10
            if budget_version == 2:
                with pytest.raises(FrameworkModelBudgetExceeded, match="tokens"):
                    await send(messages, "invoke-with-archive")
                assert len(requests) == (await h.calls.snapshot(h.binding)).reserved_calls == 1
                return
            await send(messages, "invoke-with-archive")
            settled = await h.calls.snapshot(h.binding)
            [first, second] = settled.calls
            assert first.phase == second.phase == "completed" and settled.actual_tokens == 20
            assert second.intent.request_sha256 == hashlib.sha256(archived).hexdigest()
            assert second.intent.reserved_input_tokens == len(visible) + 1024
            assert second.intent.reserved_output_tokens == 512
            assert original_tool.artifact == source_artifact and canonical_model_input(inputs(messages)) == archived
            assert len(requests) == 2 and "Model-visible result" in json.dumps(requests[-1]["body"])
            assert "not-visible-on-model-wire:" not in json.dumps(requests[-1]["body"])
            with pytest.raises(FrameworkModelRecoveryRequired, match="position_already_started"):
                await send(messages, "invoke-with-archive")
            huge_text = original_tool.model_copy(update={"content": "x" * 24_000})
            with pytest.raises(FrameworkModelBudgetExceeded, match="tokens"):
                await send([user, initial, huge_text], "invoke-with-huge-visible-input")
            assert len(requests) == 2 and await h.calls.snapshot(h.binding) == settled


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_unknown_request_is_charged_once_and_checkpoint_replay_cannot_resend(harness, transport):
    with _provider(transport, status=503) as (url, requests):
        async with governed(harness, _config(transport, url)) as h:
            with pytest.raises(DeepAgentRuntimeError):
                await execute(h)
            snapshot = await h.calls.snapshot(h.binding)
            assert snapshot.reserved_calls == snapshot.unknown_calls == 1 and len(requests) == 1
            assert snapshot.charged_tokens == snapshot.calls[0].intent.reserved_tokens
            from src.application.models.framework_model_budget_projection import read_model_budget_material
            original = await h.policy.capture_root_budget(h.binding)
            assert read_model_budget_material(h.binding, original) == snapshot
            with pytest.raises(DeepAgentRuntimeError, match="retry"):
                await execute(h, replace(h.request, continue_from_checkpoint=True))
            assert len(requests) == 1 and await h.calls.snapshot(h.binding) == snapshot


def force_summary(monkeypatch):
    from src.application.deep_agents import model_call_middleware

    original = model_call_middleware.compute_summarization_defaults

    def small_context(model):
        return {**original(model), "trigger": ("messages", 2), "keep": ("messages", 1),
            "truncate_args_settings": None}

    monkeypatch.setattr(model_call_middleware, "compute_summarization_defaults", small_context)


def history(request):
    return replace(request, messages=[{"role": "user", "content": "old fixture question"},
        {"role": "assistant", "content": "old fixture answer"},
        {"role": "user", "content": "review the latest fixture"}])


@pytest.mark.asyncio
@pytest.mark.parametrize("response_messages", [
    [AIMessage(content="  frozen summary  ")],
    [AIMessage(content=" \n ")],
    [AIMessage(content="first"), AIMessage(content="second")],
], ids=["original", "empty", "multiple"])
async def test_summary_callback_consumes_only_one_original_model_message(monkeypatch, response_messages):
    from langchain.agents.middleware.types import ModelResponse
    from langchain_core.language_models.fake_chat_models import FakeListChatModel

    from src.application.deep_agents import model_call_middleware as middleware
    from src.application.models.framework_model_call_policy import graph_model_logical_call_id

    execution = SimpleNamespace(checkpoint_ns="model:original", task_id="original")
    monkeypatch.setattr(middleware, "get_runtime", lambda: SimpleNamespace(execution_info=execution))
    binding = SimpleNamespace(binding_id="binding")
    selected = SimpleNamespace(intent=SimpleNamespace(
        purpose="summary", branch_id="root",
        logical_call_id=graph_model_logical_call_id(binding, branch_id="root",
            checkpoint_namespace=execution.checkpoint_ns, task_id=execution.task_id, purpose="summary")))
    owner = SimpleNamespace(binding=binding)
    model = FakeListChatModel(responses=["unexpected send"])
    policy = SimpleNamespace(
        invoke=AsyncMock(return_value=ModelResponse(result=response_messages)),
    )
    source = [HumanMessage(content="original source", id="source-1")]
    configured = middleware.configure_model_policy({"middleware": []}, policy=policy, owner=owner, model=model,
        model_key="model", completed_response=selected)
    summary = configured["middleware"][0]
    graph_call = configured["middleware"][1]
    assert graph_call._completed_response is None

    if len(response_messages) == 1 and response_messages[0].text.strip():
        assert await summary._acreate_summary(source) == "frozen summary"
    else:
        with pytest.raises(DeepAgentRuntimeError, match="empty summary|one AI message"):
            await summary._acreate_summary(source)
    policy.invoke.assert_awaited_once()
    restored = policy.invoke.await_args.kwargs
    with pytest.raises(DeepAgentRuntimeError, match="cannot send"):
        await restored["send"]()
    assert restored["owner"] is owner and restored["completed_response"] is selected
    assert restored["execution_info"] is execution and restored["purpose"] == "summary"
    assert restored["branch_name"] is None and restored["tools"] == [] and restored["options"] == {}
    request, = restored["messages"]
    assert isinstance(request, HumanMessage) and "original source" in request.text


@pytest.mark.asyncio
async def test_summary_reservation_is_consumed_once_and_only_on_the_root(monkeypatch):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from src.application.deep_agents import model_call_middleware as middleware
    from src.application.models.framework_model_call_policy import graph_model_logical_call_id

    execution = SimpleNamespace(checkpoint_ns="model:original", task_id="original")
    monkeypatch.setattr(middleware, "get_runtime", lambda: SimpleNamespace(execution_info=execution))
    owner = SimpleNamespace(binding=SimpleNamespace(binding_id="binding"), task_id="owner")
    selected = SimpleNamespace(intent=SimpleNamespace(purpose="summary", branch_id="root",
        logical_call_id=graph_model_logical_call_id(owner.binding, branch_id="root",
            checkpoint_namespace=execution.checkpoint_ns, task_id=execution.task_id, purpose="summary")))
    policy = SimpleNamespace(model_transport=lambda key: "openai_chat_completions",
        invoke=AsyncMock(return_value=AIMessage(content="restored")))
    configured = middleware.configure_model_policy({"subagents": [{"name": "reviewer"}]},
        policy=policy, owner=owner, model=FakeListChatModel(responses=["unexpected"]),
        model_key="model", ready_call=selected)
    summary, graph = configured["middleware"]
    child_summary, child_graph = configured["subagents"][0]["middleware"]
    assert graph._ready_call is child_graph._ready_call is child_summary.pending_summary is None
    source = [HumanMessage(content="original", id="source")]
    assert await summary._acreate_summary(source) == "restored"
    assert policy.invoke.await_args.kwargs["ready_call"] is selected
    with pytest.raises(DeepAgentRuntimeError, match="cannot send twice"):
        await summary._acreate_summary(source)
    policy.invoke.assert_awaited_once()
    execution.checkpoint_ns, execution.task_id = "model:next", "next"
    assert await summary._acreate_summary(source) == "restored"
    assert policy.invoke.await_count == 2 and policy.invoke.await_args.kwargs["ready_call"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["ready_call", "completed_response"])
@pytest.mark.parametrize("branch", [None, "code-review-researcher"])
async def test_selected_main_rejects_summary_before_offload_and_allows_it_at_later_positions(
        monkeypatch, selection, caplog, branch):
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from src.application.deep_agents import model_call_middleware as middleware
    from src.application.models.framework_model_call_policy import graph_branch_lineage, graph_model_logical_call_id
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    force_summary(monkeypatch)
    prefix = "tools:parent|" if branch else ""
    execution = SimpleNamespace(checkpoint_ns=prefix + "model:original", task_id="original")
    branch_id, _ = graph_branch_lineage(branch_name=branch, checkpoint_namespace=execution.checkpoint_ns)
    purpose = "subagent" if branch else "agent"
    runtime = SimpleNamespace(execution_info=execution)
    monkeypatch.setattr(middleware, "get_runtime", lambda: runtime)
    binding = SimpleNamespace(binding_id="binding")
    owner = SimpleNamespace(binding=binding, task_id="owner")
    selected = SimpleNamespace(intent=SimpleNamespace(attempt_id="attempt", purpose=purpose, branch_id=branch_id,
        logical_call_id=graph_model_logical_call_id(binding, branch_id=branch_id,
            checkpoint_namespace=execution.checkpoint_ns, task_id=execution.task_id, purpose=purpose)))
    model = FakeListChatModel(responses=["unexpected"])
    policy = SimpleNamespace(model_transport=lambda key: "openai_chat_completions",
        invoke=AsyncMock(return_value=ModelResponse(result=[AIMessage(content="original")])))
    options = {"subagents": [{"name": branch}]} if branch else {}
    configured = middleware.configure_model_policy(options, policy=policy, owner=owner, model=model,
        model_key="model", **{selection: selected})
    summary, graph = (configured["subagents"][0] if branch else configured)["middleware"]
    history = [HumanMessage(content="old", id="first"), AIMessage(content="answer", id="second"),
        HumanMessage(content="current", id="third")]
    request = ModelRequest(model=model, messages=history, tools=[], runtime=runtime, state={"messages": history})
    offload = AsyncMock(side_effect=AssertionError("Unexpected history offload"))
    monkeypatch.setattr(summary, "_aoffload_inline_media", offload)
    handler = AsyncMock()
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="selected root model"):
        await summary.awrap_model_call(request, handler)
    assert any(item.getMessage() == "framework_summary_before_selected_model_rejected"
        and item.model_attempt_id == "attempt" for item in caplog.records)
    policy.invoke.assert_not_awaited()
    offload.assert_not_awaited()
    handler.assert_not_awaited()
    await graph.awrap_model_call(request, handler)
    assert policy.invoke.await_args.kwargs[selection] is selected
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="selected root model"):
        await summary.awrap_model_call(request, handler)
    offload.assert_not_awaited()
    execution.checkpoint_ns, execution.task_id = (
        ("tools:sibling|model:original", "original") if branch else ("model:next", "next"))
    with pytest.raises(AssertionError, match="Unexpected history offload"):
        await summary.awrap_model_call(request, handler)
    offload.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["ready_call", "completed_response"])
async def test_selected_summary_cannot_be_skipped_when_sdk_does_not_trigger(selection, caplog):
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from src.application.deep_agents.model_call_middleware import configure_model_policy

    selected = SimpleNamespace(intent=SimpleNamespace(purpose="summary", branch_id="root", attempt_id="original"))
    owner = SimpleNamespace(binding=SimpleNamespace(binding_id="binding"))
    configured = configure_model_policy({}, policy=None, owner=owner,
        model=FakeListChatModel(responses=["unexpected"]), model_key="model", **{selection: selected})
    summary, graph = configured["middleware"]
    assert graph._ready_call is graph._completed_response is None
    request = SimpleNamespace(state={}, messages=[HumanMessage(content="short", id="m")],
        system_message=None, tools=[], override=lambda **kwargs: request)
    handler = AsyncMock()
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="selected summary"):
        await summary.awrap_model_call(request, handler)
    handler.assert_not_awaited()
    assert summary.pending_summary is selected
    assert any(item.getMessage() == "framework_selected_summary_not_consumed"
        and item.model_attempt_id == "original" for item in caplog.records)


@pytest.mark.asyncio
async def test_automatic_summary_and_main_request_share_root_ledger(harness, monkeypatch):
    force_summary(monkeypatch)
    with _provider("openai_chat_completions") as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url),
                binding_overrides={"runtime_version": "v2.3.0"}) as h:
            result = await execute(h, replace(history(h.request), summary_coverage_version=1))
            assert result.output_text == "fixture answer" and len(requests) == 2
            from src.schemas.framework_summary import FrameworkNativeSummaryCoverage

            assert result.metadata["native_terminal"]["scope"] == "native_graph_terminal_only"
            coverage = FrameworkNativeSummaryCoverage.model_validate(result.metadata["native_summary_coverage"])
            coverage.require_messages(result.framework_messages)
            assert coverage.summary_message["data"]["additional_kwargs"]["lc_source"] == "summarization"
            assert result.framework_messages[-1]["data"]["content"] == "fixture answer"
            snapshot = await h.calls.snapshot(h.binding)
            assert [call.intent.purpose for call in snapshot.calls] == ["summary", "agent"]
            assert snapshot.actual_tokens == 20 and {call.intent.branch_id for call in snapshot.calls} == {"root"}
            assert all(call.phase == "completed" for call in snapshot.calls)
            from src.application.models.framework_model_budget_projection import read_model_budget_material
            assert read_model_budget_material(h.binding, result.metadata["root_model_budget"]) == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("summary_text", ["", " \n\t"])
async def test_empty_native_summary_cannot_replace_history_or_start_the_main_request(
    harness, monkeypatch, transport, summary_text, caplog,
):
    from tests.test_framework_chat_models import _reply

    force_summary(monkeypatch)
    reply = _reply(transport)
    if transport == "openai_chat_completions":
        reply["choices"][0]["message"]["content"] = summary_text
    elif transport == "openai_responses":
        reply["output"][0]["content"][0]["text"] = summary_text
    elif transport == "anthropic_messages":
        reply["content"][0]["text"] = summary_text
    else:
        reply["candidates"][0]["content"]["parts"][0]["text"] = summary_text
    with _provider(transport, first_reply=reply) as (url, requests):
        async with governed(harness, _config(transport, url)) as h:
            with pytest.raises(DeepAgentRuntimeError, match="empty summary"):
                await execute(h, history(h.request))
            snapshot = await h.calls.snapshot(h.binding)
            call, = snapshot.calls
            assert call.intent.purpose == "summary" and call.phase == "completed"
            assert snapshot.actual_tokens == 10 and snapshot.unknown_calls == 0
            assert len(requests) == snapshot.reserved_calls == 1
            events = [item for item in caplog.records if item.message == "framework_summary_empty"]
            assert len(events) == 1 and events[0].binding_id == h.binding.binding_id
            assert events[0].model_key == h.request.model_key and events[0].branch_name is None
            assert "old fixture question" not in events[0].message


@pytest.mark.asyncio
async def test_failed_summary_has_no_implicit_middleware_retry(harness, monkeypatch):
    force_summary(monkeypatch)
    with _provider("openai_chat_completions", status=503) as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            with pytest.raises(DeepAgentRuntimeError):
                await execute(h, history(h.request))
            snapshot = await h.calls.snapshot(h.binding)
            assert len(requests) == snapshot.unknown_calls == snapshot.reserved_calls == 1
            assert snapshot.calls[0].intent.purpose == "summary"


@pytest.mark.parametrize("selection_attribute", ["completed_response", "ready_call"])
def test_configure_model_policy_routes_selected_subagent_model_call_only_to_child_middleware(selection_attribute):
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from src.application.deep_agents.model_call_middleware import configure_model_policy

    selected = SimpleNamespace(intent=SimpleNamespace(purpose="subagent", branch_id="subagent-abc"))
    selection = {selection_attribute: selected}
    configured = configure_model_policy({
        "middleware": [],
        "subagents": [{"name": "code-review-researcher", "middleware": []}],
    }, policy=SimpleNamespace(), owner=object(), model=FakeListChatModel(responses=["unused"]),
        model_key="test-model", **selection)

    root_call = configured["middleware"][-1]
    child_call = configured["subagents"][0]["middleware"][-1]
    assert getattr(root_call, "_" + selection_attribute) is None
    assert getattr(child_call, "_" + selection_attribute) is selected


@pytest.mark.asyncio
@pytest.mark.parametrize("selection_attribute", ["completed_response", "ready_call"])
@pytest.mark.parametrize("same_position", [False, True])
async def test_selected_subagent_model_call_is_scoped_to_its_native_graph_position(same_position, selection_attribute):
    from langchain.agents.middleware.types import ModelRequest, ModelResponse
    from langchain_core.language_models.fake_chat_models import FakeListChatModel
    from langchain_core.messages import AIMessage
    from src.application.models.framework_model_call_policy import graph_branch_lineage, graph_model_logical_call_id
    from src.application.models.framework_model_middleware import FrameworkModelCallMiddleware

    binding = SimpleNamespace(binding_id="binding")
    execution = SimpleNamespace(thread_id="thread", task_id="child-task", checkpoint_ns="tools:parent|model:child")
    branch_id, _ = graph_branch_lineage(branch_name="code-review-researcher",
        checkpoint_namespace=execution.checkpoint_ns)
    intent = SimpleNamespace(logical_call_id=graph_model_logical_call_id(binding, branch_id=branch_id,
        checkpoint_namespace=execution.checkpoint_ns if same_position else "tools:other|model:child",
        task_id=execution.task_id, purpose="subagent"))
    selected = SimpleNamespace(intent=intent)
    observed = {}

    async def invoke(**kwargs):
        observed.update(kwargs)
        return ModelResponse(result=[AIMessage(content="selected")])

    policy = SimpleNamespace(invoke=invoke, model_transport=lambda _model_key: None)
    model = FakeListChatModel(responses=["unused"])
    middleware = FrameworkModelCallMiddleware(policy=policy, owner=SimpleNamespace(binding=binding, task_id="owner-task"),
        model_key="test-model", branch_name="code-review-researcher", **{selection_attribute: selected})
    request = ModelRequest(model=model, messages=[HumanMessage(content="question")], tools=[],
        tool_choice=None, model_settings={}, runtime=SimpleNamespace(execution_info=execution))
    await middleware.awrap_model_call(request, lambda _request: pytest.fail("test policy owns invocation"))

    assert observed.get(selection_attribute) is (selected if same_position else None)


@pytest.mark.asyncio
async def test_named_subagent_uses_explicit_root_policy(harness, tmp_path):
    reply = _tool_reply("openai_chat_completions")
    reply["choices"][0]["message"]["tool_calls"][0]["function"] = {"name": "task", "arguments": json.dumps({
        "description": "Inspect only the fixture.", "subagent_type": "code-review-researcher"})}
    with _provider("openai_chat_completions", first_reply=reply) as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            # A prior Turn using the same provider must not permanently remove
            # tools from later Turns that explicitly enable a bounded child.
            model = await h.models.resolve_langchain_chat_model(h.request.model_key)
            h.adapter._configure_harness(model, read_only_filesystem_enabled=False,
                read_only_max_file_size_mb=1, context={})
            result = await execute(h, replace(h.request, read_only_filesystem_enabled=True, cognitive_subagents_enabled=True,
                context={"project_root": str(tmp_path)}))
            snapshot = await h.calls.snapshot(h.binding)
            assert len(requests) == snapshot.reserved_calls == 3 and snapshot.actual_tokens == 30, {
                "streaming": [request["body"].get("stream") for request in requests],
                "calls": [(call.intent.purpose, call.phase) for call in snapshot.calls],
                "tool_results": [message for message in result.messages if message.get("role") == "tool"]}
            child, = [call for call in snapshot.calls if call.intent.purpose == "subagent"]
            assert child.intent.parent_branch_id == "root" and child.intent.branch_id != "root"
            assert all(call.phase == "completed" for call in snapshot.calls)
            from src.application.models.framework_model_budget_projection import read_model_budget_material
            assert read_model_budget_material(h.binding, result.metadata["root_model_budget"]) == snapshot


@pytest.mark.asyncio
async def test_completed_response_without_usage_preserves_original_reservation_material(harness):
    from src.application.models.framework_model_budget_projection import read_model_budget_material
    from tests.test_framework_chat_models import _reply

    reply = _reply("openai_chat_completions")
    reply.pop("usage")
    with _provider("openai_chat_completions", first_reply=reply) as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            result = await execute(h)
            original = read_model_budget_material(h.binding, result.metadata["root_model_budget"])
            assert original == await h.calls.snapshot(h.binding)
            assert len(requests) == original.unmeasured_calls == 1 and original.unknown_calls == 0
            assert original.actual_tokens == 0 and original.calls[0].usage is None
            assert original.charged_tokens == original.calls[0].intent.reserved_tokens > 0


@pytest.mark.asyncio
async def test_official_structured_output_still_uses_same_policy(harness):
    from langchain.agents import create_agent
    from langchain.agents.structured_output import ProviderStrategy
    from pydantic import BaseModel
    from src.application.deep_agents.model_call_middleware import FrameworkModelCallMiddleware

    class Review(BaseModel):
        summary: str

    reply = _tool_reply("openai_chat_completions")
    reply["choices"][0].update(finish_reason="stop", message={"role": "assistant",
        "content": '{"summary":"fixture"}'})
    with _provider("openai_chat_completions", first_reply=reply) as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            model = await h.models.resolve_langchain_chat_model(h.request.model_key)
            async with h.provider.open(owner=h.owner.runtime_owner) as saver:
                agent = create_agent(model=model, response_format=ProviderStrategy(Review), checkpointer=saver,
                    middleware=[FrameworkModelCallMiddleware(policy=h.policy, owner=h.owner.runtime_owner,
                        model_key=h.request.model_key)])
                result = await agent.ainvoke({"messages": h.request.messages},
                    {"configurable": {"thread_id": h.binding.turn_id}}, durability="sync")
            assert result["structured_response"].summary == "fixture" and len(requests) == 1
            assert requests[0]["body"]["response_format"]["type"] == "json_schema"
            assert (await h.calls.snapshot(h.binding)).actual_tokens == 10


@pytest.mark.asyncio
async def test_governed_request_bypasses_global_model_cache(harness):
    from langchain.agents import create_agent
    from langchain_core.caches import InMemoryCache
    from langchain_core.globals import get_llm_cache, set_llm_cache
    from src.application.deep_agents.model_call_middleware import FrameworkModelCallMiddleware

    previous = get_llm_cache()
    set_llm_cache(InMemoryCache())
    try:
        with _provider("openai_chat_completions") as (url, requests):
            async with governed(harness, _config("openai_chat_completions", url)) as h:
                model = await h.models.resolve_langchain_chat_model(h.request.model_key)
                await create_agent(model=model).ainvoke({"messages": h.request.messages})
                assert len(requests) == 1
                async with h.provider.open(owner=h.owner.runtime_owner) as saver:
                    agent = create_agent(model=model, checkpointer=saver,
                        middleware=[FrameworkModelCallMiddleware(policy=h.policy, owner=h.owner.runtime_owner,
                            model_key=h.request.model_key)])
                    await agent.ainvoke({"messages": h.request.messages},
                        {"configurable": {"thread_id": h.binding.turn_id}}, durability="sync")
                assert len(requests) == 2
                assert (await h.calls.snapshot(h.binding)).reserved_calls == 1
    finally:
        set_llm_cache(previous)


@pytest.mark.asyncio
async def test_model_configuration_change_after_resolution_blocks_before_http(harness, monkeypatch):
    with _provider("openai_chat_completions") as (url, requests):
        config = _config("openai_chat_completions", url)
        async with governed(harness, config) as h:
            resolve = h.models.resolve_langchain_chat_model

            async def changed(key):
                model = await resolve(key)
                h.registry.current = config.model_copy(update={"temperature": 0.7})
                return model

            monkeypatch.setattr(h.adapter, "_model_resolver", changed)
            with pytest.raises(DeepAgentRuntimeError, match="configuration"):
                await execute(h)
            assert requests == [] and (await h.calls.snapshot(h.binding)).reserved_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_response_settlement_failure_never_reissues_provider_request(harness, monkeypatch, caplog, committed):
    with _provider("openai_chat_completions") as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            complete = h.calls.complete

            async def interrupted_commit(*args, **kwargs):
                if committed:
                    await complete(*args, **kwargs)
                raise ConnectionError("injected completion acknowledgement failure")

            with monkeypatch.context() as patch:
                patch.setattr(h.calls, "complete", interrupted_commit)
                with pytest.raises(DeepAgentRuntimeError, match="acknowledgement"):
                    await execute(h)
            snapshot = await h.calls.snapshot(h.binding)
            call, = snapshot.calls
            assert len(requests) == 1 and call.phase == ("completed" if committed else "invoking")
            assert snapshot.charged_tokens == (10 if committed else call.intent.reserved_tokens)
            assert "framework_model_response_settlement_failed" in caplog.messages
            with pytest.raises(DeepAgentRuntimeError, match="retry"):
                await execute(h, replace(h.request, continue_from_checkpoint=True))
            assert len(requests) == 1 and await h.calls.snapshot(h.binding) == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["cancelled", "owner_lost"])
async def test_response_visibility_window_preserves_uncertainty(harness, monkeypatch, failure):
    with _provider("openai_chat_completions") as (url, requests):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            invoke = h.policy.invoke
            received, release = asyncio.Event(), asyncio.Event()

            async def response_window(**kwargs):
                send = kwargs["send"]

                async def delayed_visibility():
                    response = await send()
                    received.set()
                    await release.wait()
                    return response

                return await invoke(**{**kwargs, "send": delayed_visibility})

            monkeypatch.setattr(h.policy, "invoke", response_window)
            task = asyncio.create_task(execute(h))
            try:
                await asyncio.wait_for(received.wait(), 10)
                assert len(requests) == 1
                if failure == "cancelled":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                else:
                    assert await h.store.renew_turn_execution(h.session_id, h.owner.lease_token, 0)
                    release.set()
                    with pytest.raises(ContinuationLeaseLostError, match="owner is no longer active"):
                        await task
                snapshot = await h.calls.snapshot(h.binding)
                call, = snapshot.calls
                assert call.phase == ("unknown" if failure == "cancelled" else "invoking")
                assert call.usage is None and snapshot.charged_tokens == call.intent.reserved_tokens
                assert len(requests) == 1
                if failure == "owner_lost":
                    with pytest.raises(ContinuationLeaseLostError):
                        await execute(h, replace(h.request, continue_from_checkpoint=True))
                    assert len(requests) == 1 and await h.calls.snapshot(h.binding) == snapshot
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
