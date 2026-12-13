"""Native graph stream observations stay outside native messages/checkpoints."""
from dataclasses import replace
import json
import os
import time

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.model_clients.http_observation import observe_provider_call
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.schemas.model_config import ModelCapabilities
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _tool_reply
from tests.test_framework_model_policy import governed, execute, force_summary, history
from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, repeated_terminal_usage, stream_metric


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="requires actual RustFS with PG/Redis")


def delayed_body(handler, raw):
    # Headers are delivered before any model text. No timing is inferred from
    # whole-response wall time or the final projected assistant string.
    handler.wfile.flush()
    time.sleep(.06)
    handler.wfile.write(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant,transport", [
    (variant, transport)
    for variant in ("complete", "missing-output", "zero-output", "missing-terminal", "nonstream", "gzip")
    for transport in TRANSPORTS
] + [("repeated-usage", "openai_chat_completions")])
async def test_graph_protocol_keeps_stream_performance_with_original_evidence_only(harness, tmp_path, variant, transport):
    labels = {"source": "native_graph", "transport": transport}
    outcome = "unconfirmed" if variant in {"missing-output", "missing-terminal", "repeated-usage"} else "measured"
    before_tokens = stream_metric(TOKENS, **labels)
    before_observations = stream_metric(OBSERVATIONS, **labels, outcome=outcome)
    def events(values):
        if variant == "repeated-usage":
            return repeated_terminal_usage(values)
        if variant in {"missing-output", "zero-output"}:
            if transport == "openai_chat_completions": usage, key = values[0]["usage"], "completion_tokens"
            elif transport == "openai_responses": usage, key = values[-1]["response"]["usage"], "output_tokens"
            elif transport == "anthropic_messages": usage, key = values[-2]["usage"], "output_tokens"
            else: usage, key = values[-1]["usageMetadata"], "candidatesTokenCount"
            if variant == "missing-output": usage.pop(key)
            else: usage[key] = 0
        elif variant == "missing-terminal":
            if transport == "openai_chat_completions": values[0]["choices"][0]["finish_reason"] = None
            elif transport in {"openai_responses", "anthropic_messages"}: values = values[:-1]
            else: values[0]["candidates"][0].pop("finishReason")
        return values
    with _provider(transport, stream_events=events, write_body=delayed_body,
            content_encoding="gzip" if variant == "gzip" else None) as (url, sends):
        config = _config(transport, url, capabilities=ModelCapabilities(streaming=variant != "nonstream"))
        async with governed(harness, config) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"):
                h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            deltas = []
            async def receive(value): deltas.append(value)
            try:
                # A parent observation is not the physical graph attempt. Each
                # graph model invocation must bind and drain its own observer.
                with observe_provider_call("unrelated-parent", "openai_chat_completions") as parent:
                    result = await execute(h, replace(h.request, on_model_chunk=receive))
                snapshot = await h.calls.snapshot(h.binding)
                call, = snapshot.calls
                selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                saved = await evidence.read_response(h.binding, call.intent, selected.response)
                observed = saved.get("observations", {}).get("stream_performance_v1")
                if variant == "nonstream":
                    assert observed is None and not deltas
                    assert stream_metric(OBSERVATIONS, **labels, outcome=outcome) == before_observations
                else:
                    assert observed is not None, "Native graph streaming has no separately persisted first-text performance observation"
                    assert observed["request_attempt_count"] == 1 and observed["ttft_ms"] >= 40
                    assert observed["headers_ms"] < observed["ttft_ms"] <= observed["response_total_ms"]
                    assert observed["text_delta_count"] == len(deltas) and "".join(deltas) == result.output_text
                    if variant == "repeated-usage":
                        assert call.usage.output_tokens == 338
                        assert observed["output_tokens"] == 169
                        assert "repeated_terminal_usage" in observed["limitations"]
                        assert observed["output_tokens_per_second"] is None
                    elif variant in {"missing-output", "missing-terminal"}:
                        assert observed["output_tokens_per_second"] is None
                    else:
                        output = 0 if variant == "zero-output" else 3
                        assert observed["output_tokens"] == output
                        assert observed["output_tokens_per_second"] == pytest.approx(output * 1000 / observed["response_total_ms"])
                    if variant == "missing-output": assert observed["output_tokens"] is None
                    if variant == "missing-terminal": assert "protocol_terminal_unconfirmed" in observed["limitations"]
                    if transport != "openai_chat_completions":
                        import hashlib
                        wire, = call.wire_observations
                        raw = (await objects.read_object_uri(wire.response.storage_uri))["content"]
                        assert observed["native_response_sha256"] == hashlib.sha256(raw).hexdigest()
                        assert observed["output_usage_source"] == "captured_native_stream"
                assert len(sends) == 1 and parent.request_attempt_count == 0
                assert saved["data"]["messages"] == [message for message in result.framework_messages if message["type"] == "ai"]
                assert "stream_performance_v1" not in json.dumps(result.framework_messages)
                assert "stream_performance_v1" not in json.dumps(sends)
                assert "observations" not in saved or saved["observations"]["authoritative"] is False
                before = snapshot
                await h.provider.close()
                again = await evidence.read_response(h.binding, call.intent, selected.response)
                assert again == saved and len(sends) == 1 and await h.calls.snapshot(h.binding) == before
                assert stream_metric(TOKENS, **labels) - before_tokens == (
                    3 if variant in {"complete", "gzip"} else 0)
                assert stream_metric(OBSERVATIONS, **labels, outcome=outcome) - before_observations == (0 if variant == "nonstream" else 1)
                (tmp_path / "original-graph-response.json").write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                (tmp_path / "native-framework-messages.json").write_text(json.dumps(result.framework_messages, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport,duplicate", [(name, False) for name in TRANSPORTS]
    + [("openai_chat_completions", True)])
async def test_structured_stream_keeps_one_measurement_with_its_local_tool_receipt(harness, transport, duplicate):
    from tests.test_framework_structured_result import guidance, structured_tool_reply

    # §1219: the second physical stream returned one AIMessage and the
    # ToolStrategy receipt. Neither the receipt nor its content is model text.
    labels = {"source": "native_graph", "transport": transport}
    outcome = "unconfirmed" if duplicate else "measured"
    before = stream_metric(OBSERVATIONS, **labels, outcome=outcome)
    tokens = stream_metric(TOKENS, **labels)
    def events(values):
        return repeated_terminal_usage(values, reason="tool_calls") if duplicate else values

    with _provider(transport, first_reply=structured_tool_reply(transport, guidance()),
            stream_events=events) as (url, sends):
        async with governed(harness, _config(transport, url, capabilities=ModelCapabilities(streaming=True))) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"):
                h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            deltas = []
            async def receive(value): deltas.append(value)
            try:
                result = await execute(h, replace(h.request, structured_output_version=1, on_model_chunk=receive))
                assert result.metadata["structured_result"] == guidance() and not deltas
                snapshot = await h.calls.snapshot(h.binding)
                call, = snapshot.calls
                assert call.usage.output_tokens == (338 if duplicate else 3)
                selected, = [row for row in call.response_observations if row.observation_id == call.settled_response_id]
                saved = await evidence.read_response(h.binding, call.intent, selected.response)
                ai, receipt = saved["data"]["messages"]
                assert (ai["type"], receipt["type"]) == ("ai", "tool")
                assert receipt["data"]["tool_call_id"] == ai["data"]["tool_calls"][0]["id"]
                assert "stream_performance_v1" not in json.dumps(saved["data"])
                observed = saved["observations"]["stream_performance_v1"]
                assert observed["request_attempt_count"] == 1 and observed["text_delta_count"] == 0
                assert observed["ttft_ms"] is None and "text_unobserved" in observed["limitations"]
                assert observed["output_tokens"] == (169 if duplicate else 3)
                assert ("repeated_terminal_usage" in observed["limitations"]) == duplicate
                assert (observed["output_tokens_per_second"] is None) == duplicate
                assert await evidence.read_response(h.binding, call.intent, selected.response) == saved
                assert await h.calls.snapshot(h.binding) == snapshot and len(sends) == 1
                assert stream_metric(OBSERVATIONS, **labels, outcome=outcome) == before + 1
                assert stream_metric(TOKENS, **labels) == tokens + (0 if duplicate else 3)
            finally:
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("streaming", [True, False])
async def test_graph_summary_and_main_use_distinct_original_observations(harness, monkeypatch, tmp_path, transport, streaming):
    from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

    force_summary(monkeypatch)
    labels = {"source": "native_graph", "transport": transport}
    before_tokens = stream_metric(TOKENS, **labels)
    before_observations = stream_metric(OBSERVATIONS, **labels, outcome="measured")
    with _provider(transport, write_body=delayed_body) as (url, sends):
        config = _config(transport, url, capabilities=ModelCapabilities(streaming=streaming))
        async with governed(harness, config) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            deltas = []
            async def receive(value): deltas.append(value)
            request = history(replace(h.request, on_model_chunk=receive))
            native_input = messages_to_dict([
                HumanMessage(content=request.messages[0]["content"], id="summary-old-user"),
                AIMessage(content=request.messages[1]["content"], id="summary-old-ai",
                    response_metadata={"fixture_history_marker": "unchanged"}),
                HumanMessage(content=request.messages[2]["content"], id="summary-latest-user"),
            ])
            try:
                with observe_provider_call("unrelated-summary-parent", "openai_chat_completions") as parent:
                    result = await execute(h, replace(request, framework_messages=native_input))
                before = await h.calls.snapshot(h.binding)
                assert [call.intent.purpose for call in before.calls] == ["summary", "agent"]
                assert len(sends) == before.reserved_calls == 2 and before.actual_tokens == 20
                assert parent.request_attempt_count == 0
                originals = []
                for call in before.calls:
                    selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                    saved = await evidence.read_response(h.binding, call.intent, selected.response)
                    observed = saved.get("observations", {}).get("stream_performance_v1")
                    if streaming:
                        assert observed is not None, "Summary and main calls must retain separate native stream observations"
                        assert observed["request_attempt_count"] == 1 and observed["ttft_ms"] >= 40
                        assert observed["output_tokens"] == 3 and observed["output_tokens_per_second"] is not None
                        if call.intent.purpose == "agent": assert observed["text_delta_count"] == len(deltas)
                    else:
                        assert observed is None
                    assert len(call.wire_observations) == 1, "Summary HTTP must retain its own wire evidence"
                    wire, = call.wire_observations
                    assert wire.attempt_sequence == 1 and wire.response_complete
                    assert "stream_performance_v1" not in json.dumps(saved["data"])
                    if call.intent.purpose == "agent":
                        assert result.framework_messages == [*native_input, *saved["data"]["messages"]]
                    originals.append((call, selected, saved))
                    (tmp_path / (call.intent.purpose + "-response.json")).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                assert result.output_text == "fixture answer"
                assert "".join(deltas) == (result.output_text if streaming else "")
                assert "stream_performance_v1" not in json.dumps(result.framework_messages)
                await h.provider.close()
                for call, selected, saved in originals:
                    assert await evidence.read_response(h.binding, call.intent, selected.response) == saved
                assert len(sends) == 2 and await h.calls.snapshot(h.binding) == before
                assert stream_metric(TOKENS, **labels) - before_tokens == (6 if streaming else 0)
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") - before_observations == (2 if streaming else 0)
            finally:
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
async def test_anthropic_graph_http_observation_preserves_its_configured_proxy(harness):
    # The provider port is closed. Only the owned loopback HTTP proxy can reply;
    # dropping the proxy while rebinding the SDK must fail, never send elsewhere.
    with _provider("anthropic_messages", write_body=delayed_body) as (proxy_url, sends):
        async with governed(harness, _config("anthropic_messages", "http://127.0.0.1:1")) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            resolve = h.adapter._model_resolver
            async def proxied(key):
                model = await resolve(key)
                return model.model_copy(update={"anthropic_proxy": proxy_url})
            h.adapter._model_resolver = proxied
            async def receive(_): pass
            try:
                result = await execute(h, replace(h.request, on_model_chunk=receive))
                assert result.output_text == "fixture answer" and len(sends) == 1
                assert sends[0]["path"] == "http://127.0.0.1:1/v1/messages"
                assert sends[0]["fixture_header"] == "framework"
                call, = (await h.calls.snapshot(h.binding)).calls
                selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                saved = await evidence.read_response(h.binding, call.intent, selected.response)
                assert saved["observations"]["stream_performance_v1"]["request_attempt_count"] == 1
                assert call.usage.output_tokens == 3
            finally:
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
async def test_gemini_graph_native_candidates_do_not_add_thinking_tokens_to_output_rate(harness):
    def with_thinking(values):
        values[0]["usageMetadata"].update(thoughtsTokenCount=5, totalTokenCount=15)
        return values
    with _provider("google_gemini_generate_content", stream_events=with_thinking, write_body=delayed_body) as (url, sends):
        async with governed(harness, _config("google_gemini_generate_content", url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            async def receive(_): pass
            try:
                result = await execute(h, replace(h.request, on_model_chunk=receive))
                call, = (await h.calls.snapshot(h.binding)).calls
                selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                saved = await evidence.read_response(h.binding, call.intent, selected.response)
                observed = saved.get("observations", {}).get("stream_performance_v1")
                assert observed is not None, "Native Gemini candidates must have their own measured output provenance"
                assert observed["output_tokens"] == 3 and observed["output_usage_field"] == "candidatesTokenCount"
                assert call.usage.output_tokens == 8  # Preserve the official total including thought usage for budgeting.
                assert observed["output_tokens_per_second"] == pytest.approx(3000 / observed["response_total_ms"])
                assert len(sends) == 1 and "stream_performance_v1" not in json.dumps(result.framework_messages)
            finally:
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
async def test_graph_tool_only_call_and_next_model_have_distinct_observations(harness, tmp_path):
    first = _tool_reply("openai_chat_completions")
    first["choices"][0]["message"]["tool_calls"][0]["function"] = {"name":"write_todos", "arguments":'{"todos":[]}'}
    with _provider("openai_chat_completions", first_reply=first, write_body=delayed_body) as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            deltas = []
            async def receive(value): deltas.append(value)
            try:
                result = await execute(h, replace(h.request, on_model_chunk=receive))
                snapshot = await h.calls.snapshot(h.binding)
                assert len(snapshot.calls) == len(sends) == 2
                measured = []
                for call in snapshot.calls:
                    selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                    saved = await evidence.read_response(h.binding, call.intent, selected.response)
                    observed = saved.get("observations", {}).get("stream_performance_v1")
                    assert observed is not None, "Each graph model attempt must retain its own stream measurement"
                    measured.append((saved["data"]["messages"][0]["data"]["tool_calls"], observed))
                tool = next(observed for calls, observed in measured if calls)
                text = next(observed for calls, observed in measured if not calls)
                assert tool["ttft_ms"] is None and tool["text_delta_count"] == 0 and "text_unobserved" in tool["limitations"]
                assert text["ttft_ms"] >= 40 and text["text_delta_count"] == len(deltas)
                assert all(observed["request_attempt_count"] == 1 for _, observed in measured)
                assert "".join(deltas) == result.output_text == "fixture answer"
                assert "stream_performance_v1" not in json.dumps(result.framework_messages)
            finally:
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()
