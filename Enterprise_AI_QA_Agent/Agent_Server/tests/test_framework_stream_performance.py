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
from tests.test_framework_chat_models import _config, _provider, _tool_reply
from tests.test_framework_model_policy import governed, execute


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="requires actual RustFS with PG/Redis")


def delayed_body(handler, raw):
    # Headers are delivered before any model text. No timing is inferred from
    # whole-response wall time or the final projected assistant string.
    handler.wfile.flush()
    time.sleep(.06)
    handler.wfile.write(raw)


@pytest.mark.asyncio
@pytest.mark.parametrize("variant", ["complete", "missing-output", "zero-output", "missing-terminal", "nonstream"])
async def test_graph_chat_keeps_stream_performance_with_original_evidence_only(harness, tmp_path, variant):
    def events(values):
        if variant == "missing-output": values[0]["usage"].pop("completion_tokens")
        elif variant == "zero-output": values[0]["usage"]["completion_tokens"] = 0
        elif variant == "missing-terminal": values[0]["choices"][0]["finish_reason"] = None
        return values
    with _provider("openai_chat_completions", stream_events=events, write_body=delayed_body) as (url, sends):
        config = _config("openai_chat_completions", url, capabilities=ModelCapabilities(streaming=variant != "nonstream"))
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
                else:
                    assert observed is not None, "Native graph streaming has no separately persisted first-text performance observation"
                    assert observed["request_attempt_count"] == 1 and observed["ttft_ms"] >= 40
                    assert observed["headers_ms"] < observed["ttft_ms"] <= observed["response_total_ms"]
                    assert observed["text_delta_count"] == len(deltas) and "".join(deltas) == result.output_text
                    if variant in {"missing-output", "missing-terminal"}:
                        assert observed["output_tokens_per_second"] is None
                    else:
                        output = 0 if variant == "zero-output" else 3
                        assert observed["output_tokens"] == output
                        assert observed["output_tokens_per_second"] == pytest.approx(output * 1000 / observed["response_total_ms"])
                    if variant == "missing-output": assert observed["output_tokens"] is None
                    if variant == "missing-terminal": assert "protocol_terminal_unconfirmed" in observed["limitations"]
                assert len(sends) == 1 and parent.request_attempt_count == 0
                assert saved["data"]["messages"] == [message for message in result.framework_messages if message["type"] == "ai"]
                assert "stream_performance_v1" not in json.dumps(result.framework_messages)
                assert "stream_performance_v1" not in json.dumps(sends)
                assert "observations" not in saved or saved["observations"]["authoritative"] is False
                before = snapshot
                await h.provider.close()
                again = await evidence.read_response(h.binding, call.intent, selected.response)
                assert again == saved and len(sends) == 1 and await h.calls.snapshot(h.binding) == before
                (tmp_path / "original-graph-response.json").write_text(json.dumps(saved, ensure_ascii=False, indent=2), encoding="utf-8")
                (tmp_path / "native-framework-messages.json").write_text(json.dumps(result.framework_messages, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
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
