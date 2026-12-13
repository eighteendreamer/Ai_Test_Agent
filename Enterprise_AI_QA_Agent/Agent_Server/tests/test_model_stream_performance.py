"""Stream timings come from observation boundaries, never byte or chunk counts."""
import pytest


def sample(*, attempts=1, text=True, eof=True, terminal=True, usage=None, transport="openai_chat_completions"):
    from src.application.model_clients.stream_performance import StreamPerformanceObservation
    clock = [10.0]
    observed = StreamPerformanceObservation(clock=lambda: clock[0])
    for _ in range(attempts):
        observed.request_started()
    clock[0] = 10.1
    observed.headers_received()
    if text:
        clock[0] = 10.25
        observed.text_delta("many words arrive in this one delta")
        clock[0] = 10.5
        observed.text_delta("second")
    clock[0] = 11.0
    observed.response_finished(eof)
    return observed.snapshot(transport=transport, usage=usage if usage is not None else {"completion_tokens": 3},
        terminal_received=terminal, completion_status="complete")


def test_stream_boundaries_and_usage_have_explicit_denominators():
    observed = sample()
    assert observed["schema_version"] == 1 and observed["scope"] == "client_observed_text_stream"
    assert observed["ttft_boundary"] == "first_nonempty_text_delta"
    assert observed["headers_ms"] == pytest.approx(100)
    assert observed["ttft_ms"] == pytest.approx(250)
    assert observed["text_span_ms"] == pytest.approx(250)
    assert observed["response_tail_ms"] == pytest.approx(500)
    assert observed["response_total_ms"] == pytest.approx(1000)
    assert observed["text_delta_count"] == 2 and observed["output_tokens"] == 3
    assert observed["output_tokens_per_second"] == pytest.approx(3)
    assert observed["token_rate_denominator"] == "request_to_response_eof"
    assert "many words" not in str(observed)


@pytest.mark.parametrize("transport,usage", [
    ("openai_chat_completions", {"completion_tokens": 0}),
    ("openai_chat_completions", {"output_tokens": 0}),
    ("openai_responses", {"output_tokens": 0}),
    ("anthropic_messages", {"output_tokens": 0}),
    ("google_gemini_generate_content", {"candidatesTokenCount": 0}),
])
def test_native_measured_zero_is_preserved(transport, usage):
    observed = sample(usage=usage, transport=transport)
    assert observed["output_tokens"] == 0 and observed["output_tokens_per_second"] == 0


@pytest.mark.parametrize("usage", [{}, {"completion_tokens": None}, {"completion_tokens": True},
    {"completion_tokens": -1}, {"completion_tokens": "3"}])
def test_absent_or_invalid_usage_does_not_become_chunk_token_count(usage):
    observed = sample(usage=usage)
    assert observed["ttft_ms"] == pytest.approx(250)
    assert observed["output_tokens"] is None and observed["output_tokens_per_second"] is None
    assert "output_usage_unavailable" in observed["limitations"]


@pytest.mark.parametrize("options,reason", [({"attempts": 2}, "multiple_http_attempts"),
    ({"eof": False}, "response_eof_unconfirmed"), ({"terminal": False}, "protocol_terminal_unconfirmed")])
def test_incomplete_or_retried_response_never_claims_completed_token_throughput(options, reason):
    observed = sample(**options)
    assert observed["output_tokens_per_second"] is None and reason in observed["limitations"]


def test_tool_only_or_empty_text_has_no_text_ttft():
    observed = sample(text=False)
    assert observed["ttft_ms"] is None and observed["text_span_ms"] is None
    assert observed["text_delta_count"] == 0 and "text_unobserved" in observed["limitations"]


def test_no_http_request_is_not_timed_from_local_construction():
    from src.application.model_clients.stream_performance import StreamPerformanceObservation
    observed = StreamPerformanceObservation().snapshot(transport="openai_chat_completions", usage={},
        terminal_received=False, completion_status="unknown")
    assert observed["ttft_ms"] is None and observed["response_total_ms"] is None
    assert observed["request_attempt_count"] == 0


def test_terminated_but_truncated_response_has_no_completed_rate():
    from src.application.model_clients.stream_performance import StreamPerformanceObservation
    observed = StreamPerformanceObservation(clock=lambda: 10)
    observed.request_started(); observed.text_delta("partial"); observed.response_finished(True)
    result = observed.snapshot(transport="openai_chat_completions", usage={"completion_tokens": 2},
        terminal_received=True, completion_status="truncated")
    assert result["output_tokens_per_second"] is None and "response_not_complete" in result["limitations"]
    assert "response_duration_unavailable" in result["limitations"]


@pytest.mark.asyncio
async def test_graph_callbacks_capture_their_own_observer_and_only_native_text():
    import asyncio
    from langchain_core.messages import AIMessageChunk
    from langchain_core.outputs import ChatGenerationChunk
    from src.application.model_clients.http_observation import ProviderCallObservation, observe_provider_call
    from src.application.models.framework_stream_observation import FrameworkStreamObservationCallbacks
    one = ProviderCallObservation("one", "openai_chat_completions")
    two = ProviderCallObservation("two", "openai_chat_completions")
    one.stream_performance.request_started(); two.stream_performance.request_started()
    first, second = FrameworkStreamObservationCallbacks(one), FrameworkStreamObservationCallbacks(two)
    reasoning = ChatGenerationChunk(message=AIMessageChunk(content=[{"type":"thinking", "thinking":"private"}]))
    tool = ChatGenerationChunk(message=AIMessageChunk(content="", tool_call_chunks=[{
        "name":"tool", "args":"private argument", "id":"tool-call", "index":0}]))
    with observe_provider_call("unrelated", "openai_chat_completions") as parent:
        await asyncio.gather(first.on_llm_new_token("private reasoning", chunk=reasoning),
            second.on_llm_new_token("private argument", chunk=tool))
        await asyncio.gather(first.on_llm_new_token("first", chunk=ChatGenerationChunk(message=AIMessageChunk(content="first"))),
            second.on_llm_new_token("second", chunk=ChatGenerationChunk(message=AIMessageChunk(content="second"))))
        assert parent.graph_stream_observed is False
    assert one.graph_stream_observed and two.graph_stream_observed
    for observation in (one, two):
        measured = observation.stream_performance.snapshot(transport="openai_chat_completions", usage={},
            terminal_received=False, completion_status="unknown")
        assert measured["text_delta_count"] == 1 and measured["ttft_ms"] is not None


def test_repeated_chat_counters_require_a_matching_terminal_and_reset_per_attempt():
    from src.application.model_clients.stream_performance import StreamPerformanceObservation

    observer = StreamPerformanceObservation()
    usage = {"prompt_tokens": 1239, "completion_tokens": 169, "total_tokens": 1408}
    def limitations():
        return observer.snapshot(transport="openai_chat_completions", usage=usage,
            terminal_received=True, completion_status="complete")["limitations"]

    observer.request_started()
    observer.native_output_usage(usage, choices=[{"finish_reason": None}])
    observer.native_output_usage(usage, choices=[])
    assert "repeated_terminal_usage" not in limitations()
    observer.native_output_usage(usage, choices=[{"finish_reason": "stop"}])
    observer.native_output_usage({**usage, "prompt_tokens": 1238, "total_tokens": 1407}, choices=[])
    assert "repeated_terminal_usage" not in limitations()
    observer.native_output_usage(usage, choices=[])
    assert "repeated_terminal_usage" in limitations()
    observer.request_started()
    observer.native_output_usage(usage, choices=[])
    assert "repeated_terminal_usage" not in limitations()


@pytest.mark.parametrize("count", [0, 2])
def test_stream_measurement_requires_one_model_message_even_with_tool_receipts(count):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage, ToolMessage
    from src.application.model_clients.http_observation import ProviderCallObservation
    from src.application.models.framework_stream_observation import graph_stream_performance

    observed = ProviderCallObservation("fixture", "openai_chat_completions", _attempt_sequence=1,
        graph_stream_observed=True)
    messages = [AIMessage(content="fixture") for _ in range(count)]
    messages.append(ToolMessage(content="local receipt", tool_call_id="receipt"))
    assert graph_stream_performance(observed, SimpleNamespace(transport=observed.transport), messages) is None


def test_graph_fake_model_without_physical_request_does_not_get_performance_evidence():
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from src.application.model_clients.http_observation import ProviderCallObservation
    from src.application.models.framework_stream_observation import graph_stream_performance
    observed = ProviderCallObservation("fixture", "openai_chat_completions")
    observed.graph_stream_observed = True
    result = graph_stream_performance(observed, SimpleNamespace(transport="openai_chat_completions"),
        [AIMessage(content="fixture", response_metadata={"finish_reason":"stop"})])
    assert result is None, "A fake model callback without an HTTP attempt is not a measured provider stream"
