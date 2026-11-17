"""Actual parallel cognitive branches retain independent native observations."""
from dataclasses import replace
import asyncio
import hashlib
import json
import os
import threading
import time

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.model_clients.http_observation import observe_provider_call
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from tests.test_agent_task_dispatch import harness, harness as second_harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply
from tests.test_framework_model_policy import execute, governed
from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, stream_metric


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="requires actual RustFS with PG/Redis")


def text_response(transport, text, output, *, reply=None):
    reply = reply if reply is not None else _reply(transport)
    if transport == "openai_chat_completions":
        reply["choices"][0]["message"]["content"] = text
        reply["usage"].update(completion_tokens=output, total_tokens=7 + output)
    elif transport == "openai_responses":
        reply["output"][0]["content"][0]["text"] = text
        reply["usage"].update(output_tokens=output, total_tokens=7 + output)
    elif transport == "anthropic_messages":
        reply["content"][0]["text"] = text
        reply["usage"]["output_tokens"] = output
    else:
        reply["candidates"][0]["content"]["parts"][0]["text"] = text
        reply["usageMetadata"].update(candidatesTokenCount=output, totalTokenCount=7 + output)
    return reply


def branch_reply(transport, body):
    reply = _reply(transport)
    if transport == "openai_responses":
        # Each physical response needs its own native identity: add_messages
        # replaces equal IDs, which would erase a legitimate prior tool call.
        response_id = hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()[:16]
        reply["id"] = f"resp_{response_id}"
        reply["output"][0]["id"] = f"msg_{response_id}"
    # The official protocol places the system prompt in different fields.
    system = body.get("system") or body.get("instructions") or body.get("systemInstruction") or {}
    if transport == "openai_chat_completions":
        system = [message for message in body["messages"] if message["role"] in {"system", "developer"}]
    elif transport == "openai_responses":
        system = [message for message in body["input"] if message.get("role") in {"system", "developer"}]
    child = "bounded code-review evidence researcher" in json.dumps(system)
    payload = json.dumps(body)
    if child:
        text = "CHILD_ONE_PRIVATE" if "REQUEST_BRANCH_ONE" in payload else "CHILD_TWO_PRIVATE"
    elif "ROOT_FINAL" in payload or "CHILD_ONE_PRIVATE" in payload:
        text = "ROOT_FINAL"
    else:
        arguments = [{"description": f"Inspect REQUEST_BRANCH_{name}", "subagent_type": "code-review-researcher"}
            for name in ("ONE", "TWO")]
        if transport == "openai_chat_completions":
            reply["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": None,
                "tool_calls": [{"id": f"branch-{i}", "type": "function", "function": {"name": "task",
                    "arguments": json.dumps(args)}} for i, args in enumerate(arguments)]})
        elif transport == "openai_responses":
            reply["output"] = [{"type": "function_call", "id": f"fc-{i}", "status": "completed",
                "call_id": f"branch-{i}", "name": "task", "arguments": json.dumps(args)} for i, args in enumerate(arguments)]
        elif transport == "anthropic_messages":
            reply.update(stop_reason="tool_use", content=[{"type": "tool_use", "id": f"branch-{i}",
                "name": "task", "input": args} for i, args in enumerate(arguments)])
        else:
            reply["candidates"][0]["content"]["parts"] = [{"functionCall": {"id": f"branch-{i}", "name": "task",
                "args": args}, "thoughtSignature": "Zml4dHVyZS1zaWduYXR1cmU="} for i, args in enumerate(arguments)]
        return reply
    return text_response(transport, text, 5 if text == "CHILD_TWO_PRIVATE" else 3, reply=reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_parallel_cognitive_branches_keep_original_streams_budget_and_messages(harness, tmp_path, transport):
    from langchain_core.messages import HumanMessage, messages_from_dict, messages_to_dict
    from src.application.deep_agents.native_terminal import require_closed_native_messages
    labels = {"source": "native_graph", "transport": transport}
    tokens = stream_metric(TOKENS, **labels)
    count = stream_metric(OBSERVATIONS, **labels, outcome="measured")

    child_gate = threading.Barrier(2, timeout=15)
    arrivals = []
    def write_body(handler, raw):
        handler.wfile.flush()
        if b"CHILD_" in raw:
            arrivals.append(time.perf_counter())
            child_gate.wait()  # Real HTTP responses cannot finish without both children in flight.
        time.sleep(.06)
        handler.wfile.write(raw)
    with _provider(transport, response_factory=lambda body: branch_reply(transport, body), write_body=write_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            deltas, events = [], []
            async def receive(value): deltas.append(value)
            async def branch_event(value): events.append(value)
            native_input = messages_to_dict([HumanMessage(content="fixture request", id="parallel-branch-input")])
            try:
                with observe_provider_call("parallel-parent", transport) as parent:
                    result = await execute(h, replace(h.request, read_only_filesystem_enabled=True,
                        cognitive_subagents_enabled=True, max_subagent_calls_per_turn=2,
                        context={"project_root": str(tmp_path)}, framework_messages=native_input,
                        on_model_chunk=receive, on_subagent_event=branch_event))
                before = await h.calls.snapshot(h.binding)
                assert len(arrivals) == 2 and not child_gate.broken
                assert len(sends) == before.reserved_calls == 4 and before.actual_tokens == 42
                assert stream_metric(TOKENS, **labels) - tokens == 14
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") - count == 4
                assert parent.request_attempt_count == 0 and "".join(deltas) == result.output_text == "ROOT_FINAL"
                children = [call for call in before.calls if call.intent.purpose == "subagent"]
                assert len(children) == 2 and len({call.intent.branch_id for call in children}) == 2
                assert all(call.intent.parent_branch_id == "root" for call in children)
                assert sorted(event["type"] for event in events) == ["completed", "completed", "started", "started"]
                originals, observed_children, root_messages = [], [], []
                for call in before.calls:
                    assert call.phase == "completed"
                    selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                    saved = await evidence.read_response(h.binding, call.intent, selected.response)
                    assert saved["observations"]["authoritative"] is False
                    measured = saved.get("observations", {}).get("stream_performance_v1")
                    assert measured is not None and measured["request_attempt_count"] == 1
                    assert measured["output_tokens_per_second"] is not None
                    wire, = call.wire_observations
                    raw = (await objects.read_object_uri(wire.response.storage_uri))["content"]
                    if transport != "openai_chat_completions":
                        assert measured["native_response_sha256"] == hashlib.sha256(raw).hexdigest()
                    message, = saved["data"]["messages"]
                    output = 5 if "CHILD_TWO_PRIVATE" in json.dumps(message["data"]["content"]) else 3
                    assert measured["output_tokens"] == call.usage.output_tokens == output
                    assert call.usage.total_tokens == 7 + output
                    assert measured["output_tokens_per_second"] == pytest.approx(output * 1000 / measured["response_total_ms"])
                    if call.intent.purpose == "subagent":
                        assert measured["ttft_ms"] >= 40 and measured["text_delta_count"] == 1
                        observed_children.append(message["data"]["content"])
                    else:
                        root_messages.append(message)
                        if message["data"]["tool_calls"]:
                            assert measured["ttft_ms"] is None and measured["text_delta_count"] == 0
                        else:
                            assert measured["text_delta_count"] == len(deltas)
                    originals.append((call, selected, saved))
                    (tmp_path / (call.intent.attempt_id + ".json")).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                assert "CHILD_ONE_PRIVATE" in json.dumps(observed_children) and "CHILD_TWO_PRIVATE" in json.dumps(observed_children)
                assert [message for message in result.framework_messages if message["type"] == "ai"] == root_messages
                assert result.framework_messages[0] == native_input[0]
                assert [message["type"] for message in result.framework_messages] == ["human", "ai", "tool", "tool", "ai"]
                require_closed_native_messages(messages_from_dict(result.framework_messages))
                tools = [message for message in result.framework_messages if message["type"] == "tool"]
                assert {message["data"]["tool_call_id"] for message in tools} == {"branch-0", "branch-1"}
                for message in tools:
                    child_text = "CHILD_ONE_PRIVATE" if message["data"]["tool_call_id"] == "branch-0" else "CHILD_TWO_PRIVATE"
                    assert child_text in message["data"]["content"]
                assert "stream_performance_v1" not in json.dumps(result.framework_messages)
                await h.provider.close()
                for call, selected, saved in originals:
                    assert await evidence.read_response(h.binding, call.intent, selected.response) == saved
                assert len(sends) == 4 and await h.calls.snapshot(h.binding) == before
            finally:
                (tmp_path / "synthetic-provider-requests.json").write_text(json.dumps(sends, ensure_ascii=False, indent=2), encoding="utf-8")
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("first_transport,second_transport", [
    ("openai_chat_completions", "openai_responses"),
    ("anthropic_messages", "google_gemini_generate_content"),
    ("google_gemini_generate_content", "openai_chat_completions"),
    ("openai_responses", "anthropic_messages"),
])
async def test_independent_graphs_overlap_without_crossing_native_observations(
        harness, second_harness, tmp_path, first_transport, second_transport):
    from langchain_core.messages import HumanMessage, messages_to_dict

    root_gate = threading.Barrier(2, timeout=15)
    arrivals = []
    def write_body(handler, raw):
        handler.wfile.flush()
        arrivals.append(time.perf_counter())
        root_gate.wait()
        time.sleep(.06)
        handler.wfile.write(raw)
    with _provider(first_transport, response_factory=lambda body: text_response(first_transport, "GRAPH_ONE", 3),
            write_body=write_body) as (first_url, first_sends), _provider(second_transport,
            response_factory=lambda body: text_response(second_transport, "GRAPH_TWO", 5),
            write_body=write_body) as (second_url, second_sends):
        async with governed(harness, _config(first_transport, first_url)) as first, governed(
                second_harness, _config(second_transport, second_url)) as second:
            contexts = [(first, "GRAPH_ONE", 3, first_sends), (second, "GRAPH_TWO", 5, second_sends)]
            for h, _, _, _ in contexts:
                if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
                h.observation_objects = ArtifactStorageService(h.settings)
                h.policy._evidence = h.observation_evidence = FrameworkModelEvidence(
                    objects=h.observation_objects, writes=h.calls)
            async def run(h, text):
                deltas = []
                async def receive(value): deltas.append(value)
                native_input = messages_to_dict([HumanMessage(content=text, id=f"input-{text}")])
                result = await execute(h, replace(h.request, framework_messages=native_input, on_model_chunk=receive))
                assert "".join(deltas) == result.output_text == text
                return result, native_input, deltas
            tasks = []
            try:
                with observe_provider_call("two-root-parent", first_transport) as parent:
                    tasks = [asyncio.create_task(run(h, text)) for h, text, _, _ in contexts]
                    results = await asyncio.gather(*tasks)
                assert len(arrivals) == 2 and not root_gate.broken and parent.request_attempt_count == 0
                assert first.binding.binding_id != second.binding.binding_id and first.session_id != second.session_id
                originals = []
                for (h, text, output, sends), (result, native_input, deltas) in zip(contexts, results):
                    snapshot = await h.calls.snapshot(h.binding)
                    assert len(sends) == snapshot.reserved_calls == 1 and snapshot.actual_tokens == 7 + output
                    call, = snapshot.calls
                    assert call.intent.purpose == "agent" and call.intent.branch_id == "root" and call.phase == "completed"
                    selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                    saved = await h.observation_evidence.read_response(h.binding, call.intent, selected.response)
                    assert saved["binding_id"] == h.binding.binding_id
                    measured = saved["observations"]["stream_performance_v1"]
                    assert measured["request_attempt_count"] == 1 and measured["text_delta_count"] == len(deltas) == 1
                    assert measured["output_tokens"] == call.usage.output_tokens == output and measured["ttft_ms"] >= 40
                    assert measured["output_tokens_per_second"] == pytest.approx(output * 1000 / measured["response_total_ms"])
                    assert result.framework_messages == [*native_input, *saved["data"]["messages"]]
                    foreign = "GRAPH_TWO" if text == "GRAPH_ONE" else "GRAPH_ONE"
                    assert foreign not in json.dumps(saved) and foreign not in json.dumps(result.framework_messages)
                    wire, = call.wire_observations
                    raw = (await h.observation_objects.read_object_uri(wire.response.storage_uri))["content"]
                    assert text.encode() in raw and foreign.encode() not in raw
                    if call.intent.transport != "openai_chat_completions":
                        assert measured["native_response_sha256"] == hashlib.sha256(raw).hexdigest()
                    assert "stream_performance_v1" not in json.dumps(result.framework_messages)
                    originals.append((h, call, selected, saved, snapshot))
                    (tmp_path / (text + "-response.json")).write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                await first.provider.close()
                await second.provider.close()
                for h, call, selected, saved, snapshot in originals:
                    assert await h.observation_evidence.read_response(h.binding, call.intent, selected.response) == saved
                    assert await h.calls.snapshot(h.binding) == snapshot
                assert len(first_sends) == len(second_sends) == 1
            finally:
                for task in tasks:
                    if not task.done(): task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                for h, _, _, _ in contexts:
                    for upload in await h.calls.evidence_uploads(h.binding):
                        await h.observation_objects.delete_object_uri(upload.target.storage_uri)
                    await h.observation_objects.close()
