"""Native wire facts use the pinned SDK decoder, not normalized default counts."""
import hashlib
import gzip
import json

import pytest

from src.application.model_clients.http_observation import ProviderCallObservation
from tests.test_framework_chat_models import _reply, _stream_events


TRANSPORTS = ["openai_responses", "anthropic_messages", "google_gemini_generate_content"]


def observed(transport, *, missing=False):
    events = _stream_events(transport, _reply(transport))
    if missing:
        if transport == "openai_responses": events = events[:-1]
        elif transport == "anthropic_messages": events = events[:-1]
        else: events[0]["candidates"][0].pop("finishReason")
    raw = "".join((f"event: {event['type']}\n" if transport == "anthropic_messages" else "") +
        "data: " + json.dumps(event) + "\n\n" for event in events).encode()
    observation = ProviderCallObservation("native-fixture", transport)
    observation._attempt_sequence = 1
    observation._response_body.extend(raw)
    observation._response_complete = True
    return observation


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_decoder_reads_complete_native_usage_terminal_and_raw_digest(transport):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    observation = observed(transport)
    result = native_stream_facts(observation, transport)
    key = "candidatesTokenCount" if transport.startswith("google") else "output_tokens"
    assert result["usage"][key] == 3 and result["terminal_received"] is True
    assert result["completion_status"] == "complete" and not result["limitations"]
    assert result["response_sha256"] == hashlib.sha256(observation.response_body).hexdigest()


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_native_facts_decode_compressed_http_body_and_keep_original_digest(transport):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    observation = observed(transport)
    observation._response_headers = {"content-encoding": "gzip", "content-type": "text/event-stream"}
    observation._response_body = bytearray(gzip.compress(observation.response_body))
    result = native_stream_facts(observation, transport)
    key = "candidatesTokenCount" if transport.startswith("google") else "output_tokens"
    assert result["usage"].get(key) == 3 and result["terminal_received"] is True
    assert result["response_sha256"] == hashlib.sha256(observation.response_body).hexdigest()


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_corrupt_http_encoding_is_visible_without_changing_native_execution(transport, caplog):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    observation = observed(transport)
    observation._response_headers = {"content-encoding": "gzip"}
    observation._response_body = bytearray(b"private-broken-gzip")
    result = native_stream_facts(observation, transport)
    assert not result["usage"] and not result["terminal_received"]
    assert "native_stream_decode_failed" in result["limitations"]
    assert "model_native_stream_facts_unavailable" in caplog.messages and "private-broken-gzip" not in caplog.text


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_decoder_does_not_infer_protocol_terminal_from_eof_or_text(transport):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    result = native_stream_facts(observed(transport, missing=True), transport)
    assert result["terminal_received"] is False


@pytest.mark.parametrize("damage", ["truncated", "eof", "attempts", "malformed"])
@pytest.mark.parametrize("transport", TRANSPORTS)
def test_incomplete_or_invalid_capture_keeps_usage_unknown_with_visible_reason(transport, damage, caplog):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    observation = observed(transport)
    if damage == "truncated": observation._response_body_truncated = True
    elif damage == "eof": observation._response_complete = False
    elif damage == "attempts": observation._attempt_sequence = 2
    else: observation._response_body = bytearray(b"data: {private-malformed-body}\n\n")
    result = native_stream_facts(observation, transport)
    assert not result["usage"] and not result["terminal_received"] and result["limitations"]
    assert "private-malformed-body" not in caplog.text
    if damage == "malformed":
        from src.core.log_format import ContextFormatter
        record, = [row for row in caplog.records if row.message == "model_native_stream_facts_unavailable"]
        rendered = ContextFormatter("%(message)s").format(record)
        assert "private-malformed-body" not in rendered
        diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
        # The pinned Google reader wraps JSONDecodeError, including raw text in
        # its exception message. Log its actual class only, never that message.
        error_type = "UnknownApiResponseError" if transport.startswith("google") else "JSONDecodeError"
        assert diagnostics == {"error_type": error_type, "native_stream_logical_call_id": "native-fixture",
            "native_stream_transport": transport, "native_stream_failure_reason": "native_stream_decode_failed"}


@pytest.mark.parametrize("transport,reason,status", [
    ("openai_responses", "max_output_tokens", "truncated"),
    ("openai_responses", "failed", "failed"),
    ("anthropic_messages", "max_tokens", "truncated"),
    ("anthropic_messages", "pause_turn", "incomplete"),
    ("google_gemini_generate_content", "MAX_TOKENS", "truncated"),
    ("google_gemini_generate_content", "SAFETY", "blocked"),
])
def test_native_noncompletion_never_becomes_completed_output_rate(transport, reason, status):
    from src.application.model_clients.native_stream_facts import native_stream_facts
    response = _reply(transport)
    if transport == "openai_responses":
        response["status"] = "failed" if reason == "failed" else "incomplete"
        response["incomplete_details"] = {"reason": reason}
    elif transport == "anthropic_messages":
        response["stop_reason"] = reason
    else:
        response["candidates"][0]["finishReason"] = reason
    events = _stream_events(transport, response)
    if transport == "openai_responses": events[-1]["type"] = "response." + response["status"]
    if transport == "anthropic_messages": events[-2]["delta"]["stop_reason"] = reason
    observation = observed(transport)
    observation._response_body = bytearray("".join("data: " + json.dumps(event) + "\n\n" for event in events).encode())
    facts = native_stream_facts(observation, transport)
    assert facts["terminal_received"] is True and facts["completion_status"] == status
    observation.stream_performance.request_started()
    observation.stream_performance.text_delta("fixture answer")
    observation.stream_performance.response_finished(True)
    measured = observation.stream_performance.snapshot(transport=transport, usage=facts["usage"],
        terminal_received=facts["terminal_received"], completion_status=facts["completion_status"])
    assert measured["output_tokens"] == 3 and measured["output_tokens_per_second"] is None
    assert "response_not_complete" in measured["limitations"]
