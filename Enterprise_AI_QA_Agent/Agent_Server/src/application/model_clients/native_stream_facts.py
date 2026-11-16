"""Read native stream facts from captured bytes with the pinned SDK readers."""
import hashlib
import logging

from httpx import DecodingError as HttpxDecodingError
from httpx2 import DecodingError as Httpx2DecodingError

from src.application.model_clients.completion import model_completion_status


logger = logging.getLogger(__name__)


def _mapping(value):
    if not isinstance(value, dict):
        raise TypeError("Native stream event must be an object")
    return value


def _sse_events(body, headers, decoder):
    from httpx2 import Response

    # Match the pinned OpenAI/Anthropic stream readers: response.iter_bytes()
    # handles Content-Encoding before the official SSEDecoder sees any bytes.
    response = Response(200, content=body, headers=headers)
    try:
        yield from decoder.iter_bytes(response.iter_bytes())
    finally:
        response.close()


def _responses(body, headers):
    from openai._streaming import SSEDecoder

    usage, terminal, summary = {}, False, {}
    for event in _sse_events(body, headers, SSEDecoder()):
        if event.data == "[DONE]":
            continue  # A generic SSE sentinel is not a Responses terminal.
        value = _mapping(event.json())
        if value.get("type") in {"response.completed", "response.incomplete", "response.failed"}:
            response = _mapping(value["response"])
            usage = _mapping(response.get("usage") or {})
            terminal = True
            summary = {"finish_reason": response.get("status"),
                "stop_reason": _mapping(response.get("incomplete_details") or {}).get("reason")}
    return usage, terminal, summary


def _anthropic(body, headers):
    from anthropic._streaming import SSEDecoder

    usage, terminal, summary = {}, False, {}
    for event in _sse_events(body, headers, SSEDecoder()):
        if not event.data:
            continue
        value = _mapping(event.json())
        if value.get("type") == "message_delta":
            # message_start output_tokens=0 is not final output usage. Do not
            # carry it forward when the terminal delta omits its counter.
            usage = _mapping(value.get("usage") or {})
            summary = {"stop_reason": _mapping(value.get("delta") or {}).get("stop_reason")}
        elif value.get("type") == "message_stop":
            terminal = True
    return usage, terminal and bool(summary.get("stop_reason")), summary


def _gemini(body, headers):
    import httpx
    from google.genai._api_client import HttpResponse

    usage, terminal, summary = {}, False, {}
    response = httpx.Response(200, content=body, headers=headers)
    try:
        for segment in HttpResponse(headers=headers, response_stream=response).segments():
            value = _mapping(segment)
            if "usageMetadata" in value:
                usage = _mapping(value["usageMetadata"] or {})
            for candidate in value.get("candidates") or []:
                reason = _mapping(candidate).get("finishReason")
                if reason and reason != "FINISH_REASON_UNSPECIFIED":
                    terminal = True
                    summary = {"finish_reason": reason}
    finally:
        response.close()
    return usage, terminal, summary


_READERS = {"openai_responses": _responses, "anthropic_messages": _anthropic,
    "google_gemini_generate_content": _gemini}


def native_stream_facts(observation, transport):
    """Supplement measurements only; never authorize execution or alter output.

    No upstream counterpart (checked: ProviderCallObservation, pinned SDK
    SSEDecoder/HttpResponse readers, DTO native usage/completion readers): this
    application sidecar joins native presence with the existing captured wire.
    It replays bytes in memory, without another request or a second SSE parser.
    """
    body = observation.response_body
    result = {"usage": {}, "terminal_received": False, "completion_status": "unknown",
        "limitations": [], "response_sha256": hashlib.sha256(body).hexdigest()}
    if observation.request_attempt_count != 1:
        result["limitations"].append("multiple_http_attempts" if observation.request_attempt_count else "http_request_unobserved")
    if observation.response_body_truncated:
        result["limitations"].append("native_response_truncated")
    if not observation.response_complete:
        result["limitations"].append("response_eof_unconfirmed")
    if result["limitations"]:
        return result  # Captured fragments cannot establish final native facts.
    try:
        usage, terminal, summary = _READERS[transport](body, observation.response_headers)
    except (ValueError, TypeError, KeyError, HttpxDecodingError, Httpx2DecodingError) as exc:
        result["limitations"].append("native_stream_decode_failed")
        logger.warning("model_native_stream_facts_unavailable", extra={
            "native_stream_logical_call_id": observation.logical_call_id, "native_stream_transport": transport,
            "error_type": type(exc).__name__, "native_stream_failure_reason": "native_stream_decode_failed"})
        return result  # Observation failure must not rewrite successful native messages.
    result.update(usage=usage, terminal_received=terminal,
        completion_status=model_completion_status({**summary, "stream_terminal_received": terminal}))
    return result
