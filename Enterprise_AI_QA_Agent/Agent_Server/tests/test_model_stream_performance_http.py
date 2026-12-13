"""Actual official SDKs consume delayed SSE through the common DTO runtime."""
from contextlib import contextmanager
import asyncio
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
from threading import Thread
import time
from urllib.parse import urlsplit

import pytest

from test_model_completion_http import Registry, provider
from src.application.models.model_runtime_service import ModelRuntimeService
from src.core.config import get_settings
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.schemas.model_config import ModelConfigRecord, ModelInvocationRequest
from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, repeated_terminal_usage, stream_metric


PATHS = ["openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content", "langchain_chat"]


@pytest.mark.asyncio
@pytest.mark.parametrize("langchain", [False, True])
@pytest.mark.parametrize("output,reason", [(169, "length"), (167, "length"), (169, "stop")])
async def test_repeated_chat_usage_preserves_sdk_counts_but_never_claims_throughput(langchain, output, reason):
    from tests.test_framework_chat_models import _config, _provider
    from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch

    transport = "openai_chat_completions"
    labels = {"source": "dto", "transport": transport}
    tokens = stream_metric(TOKENS, **labels)
    unconfirmed = stream_metric(OBSERVATIONS, **labels, outcome="unconfirmed")
    with _provider(transport, stream_events=lambda events: repeated_terminal_usage(
            events, output=output, reason=reason)) as (url, sends):
        settings = get_settings().model_copy(deep=True)
        settings.model.langchain_model_adapter_enabled = langchain
        config = _config(transport, url)
        runtime = ModelRuntimeService(Registry(config), settings)
        deltas = []
        async def receive(text): deltas.append(text)
        async with runtime.stream_handler(receive):
            result = await runtime.invoke(config.key, ModelInvocationRequest(system_prompt="Local test.",
                messages=[{"role": "user", "content": "fixture"}]))
        assert len(sends) == 1 and "".join(deltas).strip() == result.text
        summary = result.response_summary
        assert summary["usage"]["output_tokens" if langchain else "completion_tokens"] == output * (2 if langchain else 1)
        observed = summary["stream_performance_v1"]
        assert observed["output_tokens"] == output
        assert "repeated_terminal_usage" in observed["limitations"]
        assert observed["output_tokens_per_second"] is None
        assert stream_metric(TOKENS, **labels) == tokens
        assert stream_metric(OBSERVATIONS, **labels, outcome="unconfirmed") == unconfirmed + 1
        report = summarize_ai_stream_batch({"schema_version": 1, "observation_window_ms": 10000,
            "samples": [{"sample_id": "one", "outcome": "complete", "performance": observed}]})
        assert report["exclusion_reasons"]["repeated_terminal_usage"] == 1
        assert report["measured_complete_count"] == 0


@contextmanager
def timed_gateway(transport, *, missing_terminal=False, output_usage="full"):
    sends = []
    with provider(transport, False, stream_variant="missing-terminal" if missing_terminal else "complete") as (url, _, _):
        target = urlsplit(url)
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_): pass
            def do_POST(self):
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                sends.append({"path": self.path, "body": json.loads(raw)})
                connection = HTTPConnection(target.hostname, target.port, timeout=5)
                try:
                    connection.request("POST", self.path, body=raw, headers={"Content-Type": "application/json"})
                    response = connection.getresponse()
                    content, content_type, status = response.read(), response.getheader("Content-Type"), response.status
                finally:
                    connection.close()
                if output_usage != "full":
                    assert transport == "openai_chat_completions"
                    frames = []
                    for line in content.splitlines(keepends=True):
                        if line.startswith(b"data: {"):
                            event = json.loads(line[6:])
                            if isinstance(event.get("usage"), dict):
                                if output_usage == "missing": event["usage"].pop("completion_tokens", None)
                                else: event["usage"]["completion_tokens"] = 0
                            line = b"data: " + json.dumps(event).encode() + b"\n"
                        frames.append(line)
                    content = b"".join(frames)
                # Pinned google-genai _aiter_response_stream parses each line
                # as JSON and does not skip SSE comments. An empty candidate
                # frame has no model text and is accepted by that SDK.
                heartbeat = (b'data: {"candidates":[]}\n\n' if transport == "google_gemini_generate_content"
                    else b": owned-sse-heartbeat\n\n")
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(heartbeat) + len(content)))
                self.end_headers()
                self.wfile.write(heartbeat); self.wfile.flush()
                time.sleep(.06)  # A first HTTP byte is deliberately earlier than model text.
                for frame in content.splitlines(keepends=True):
                    self.wfile.write(frame); self.wfile.flush()
                time.sleep(.03)
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        thread = Thread(target=server.serve_forever, daemon=True); thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", sends
        finally:
            server.shutdown(); server.server_close(); thread.join(5)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
@pytest.mark.parametrize("missing_terminal", [False, True])
async def test_actual_sdk_observes_text_ttft_and_usage_without_changing_request(tmp_path, path, missing_terminal, caplog):
    caplog.set_level(logging.INFO, logger="src.application.models.model_runtime_service")
    transport = "openai_chat_completions" if path == "langchain_chat" else path
    outcome = "unconfirmed" if missing_terminal else "measured"
    labels = {"source": "dto", "transport": transport}
    before_tokens = stream_metric(TOKENS, **labels)
    before_observations = stream_metric(OBSERVATIONS, **labels, outcome=outcome)
    with timed_gateway(transport, missing_terminal=missing_terminal) as (url, sends):
        settings = get_settings().model_copy(deep=True)
        settings.model.langchain_model_adapter_enabled = path == "langchain_chat"
        config = ModelConfigRecord(key="fixture", name="fixture", provider=("google" if transport.startswith("google") else
            "anthropic" if transport.startswith("anthropic") else "openai"), transport=transport,
            model_id="fixture-model", api_base_url=url, api_key="local-fixture-marker", max_output_tokens=512)
        runtime = ModelRuntimeService(Registry(config), settings)
        deltas = []
        async def receive(text): deltas.append(text)
        async with runtime.stream_handler(receive):
            result = await runtime.invoke("fixture", ModelInvocationRequest(system_prompt="Return fixture JSON.",
                messages=[{"role": "user", "content": "owned loopback timing request"}]))
        assert len(sends) == 1 and result.response_summary["http_request_attempt_count"] == 1
        assert "stream_performance_v1" not in json.dumps(sends)
        observed = result.response_summary.get("stream_performance_v1")
        assert observed is not None, "Actual stream has no first-text timing or output-token throughput observation"
        assert observed["ttft_ms"] >= 40 and observed["headers_ms"] < observed["ttft_ms"]
        assert observed["response_total_ms"] >= observed["ttft_ms"]
        assert observed["text_delta_count"] == len(deltas) and "".join(deltas).strip() == result.text
        if missing_terminal:
            assert observed["output_tokens_per_second"] is None
            assert "protocol_terminal_unconfirmed" in observed["limitations"]
        else:
            assert observed["output_tokens"] == 3
            assert observed["output_tokens_per_second"] == pytest.approx(3000 / observed["response_total_ms"])
        records = [record for record in caplog.records if record.getMessage() == "model_stream_performance_observed"]
        assert len(records) == 1
        ContextFilter().filter(records[0])
        rendered = ContextFormatter(LOG_FORMAT).format(records[0])
        assert '"ttft_ms":' in rendered and '"output_tokens_per_second":' in rendered
        assert result.text not in rendered and config.api_key not in rendered and url not in rendered
        assert stream_metric(OBSERVATIONS, **labels, outcome=outcome) - before_observations == 1
        assert stream_metric(TOKENS, **labels) - before_tokens == (0 if missing_terminal else 3)
        (tmp_path / "sdk-result.json").write_text(result.model_dump_json(indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("langchain", [False, True])
async def test_concurrent_dto_streams_keep_independent_clocks_and_request_counts(langchain):
    with timed_gateway("openai_chat_completions") as (url, sends):
        settings = get_settings().model_copy(deep=True); settings.model.langchain_model_adapter_enabled = langchain
        config = ModelConfigRecord(key="fixture", name="fixture", provider="openai", transport="openai_chat_completions",
            model_id="fixture-model", api_base_url=url, api_key="local-fixture-marker", max_output_tokens=512)
        runtime = ModelRuntimeService(Registry(config), settings)
        async def run():
            deltas = []
            async def receive(text): deltas.append(text)
            async with runtime.stream_handler(receive):
                result = await runtime.invoke("fixture", ModelInvocationRequest(system_prompt="Return fixture JSON.",
                    messages=[{"role":"user", "content":"fixture"}]))
            measured = result.response_summary["stream_performance_v1"]
            assert measured["request_attempt_count"] == 1 and measured["text_delta_count"] == len(deltas)
            assert measured["output_tokens"] == 3 and measured["output_tokens_per_second"] > 0
            return result
        first, second = await asyncio.gather(run(), run())
        assert len(sends) == 2 and first.response_summary["logical_call_id"] != second.response_summary["logical_call_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", PATHS)
async def test_nonstream_result_does_not_gain_invented_text_timing(path):
    transport = "openai_chat_completions" if path == "langchain_chat" else path
    before = {outcome: stream_metric(OBSERVATIONS, source="dto", transport=transport, outcome=outcome)
        for outcome in ("measured", "unconfirmed")}
    with provider(transport, False) as (url, sends, _):
        settings = get_settings().model_copy(deep=True);settings.model.langchain_model_adapter_enabled = path == "langchain_chat"
        config = ModelConfigRecord(key="fixture", name="fixture", provider=("google" if transport.startswith("google") else
            "anthropic" if transport.startswith("anthropic") else "openai"), transport=transport,
            model_id="fixture-model", api_base_url=url, api_key="local-fixture-marker", max_output_tokens=512)
        result = await ModelRuntimeService(Registry(config), settings).invoke("fixture", ModelInvocationRequest(
            system_prompt="Return fixture JSON.", messages=[{"role":"user", "content":"fixture"}]))
        assert len(sends) == 1 and "stream_performance_v1" not in result.response_summary
        assert before == {outcome: stream_metric(OBSERVATIONS, source="dto", transport=transport, outcome=outcome)
            for outcome in before}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["openai_chat_completions", "langchain_chat"])
@pytest.mark.parametrize("output_usage", ["missing", "zero"])
async def test_sdk_normalization_cannot_turn_missing_native_usage_into_measured_zero(path, output_usage):
    with timed_gateway("openai_chat_completions", output_usage=output_usage) as (url, sends):
        settings = get_settings().model_copy(deep=True);settings.model.langchain_model_adapter_enabled = path == "langchain_chat"
        config = ModelConfigRecord(key="fixture", name="fixture", provider="openai", transport="openai_chat_completions",
            model_id="fixture-model", api_base_url=url, api_key="local-fixture-marker", max_output_tokens=512)
        runtime = ModelRuntimeService(Registry(config), settings)
        async def receive(_): pass
        async with runtime.stream_handler(receive):
            result = await runtime.invoke("fixture", ModelInvocationRequest(system_prompt="Return fixture JSON.",
                messages=[{"role":"user", "content":"fixture"}]))
        assert len(sends) == 1
        observed = result.response_summary["stream_performance_v1"]
        assert observed["output_tokens"] == (None if output_usage == "missing" else 0)
        assert observed["output_tokens_per_second"] == (None if output_usage == "missing" else 0)
