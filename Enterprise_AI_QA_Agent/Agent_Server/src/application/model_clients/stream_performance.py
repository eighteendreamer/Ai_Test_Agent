"""Client-observed stream boundaries, without inferring tokenization or success."""
from dataclasses import dataclass, field
from time import perf_counter
from typing import Callable


@dataclass
class StreamPerformanceObservation:
    # No upstream counterpart (checked: ProviderCallObservation, DTO text delta
    # callbacks, local AI performance course TTFT/TPS definitions): one clock
    # must join HTTP send/EOF and parsed text without changing SDK wire input.
    clock: Callable[[], float] = field(default=perf_counter, repr=False)
    _attempts: int = 0
    _started: float | None = None
    _headers: float | None = None
    _first_text: float | None = None
    _last_text: float | None = None
    _finished: float | None = None
    _complete: bool = False
    _deltas: int = 0
    _native_output: int | None = None
    _terminal_usage: tuple[int, int, int] | None = None
    _repeated_terminal_usage: bool = False

    def request_started(self):
        self._attempts += 1
        self._started = self.clock()
        self._headers = self._first_text = self._last_text = self._finished = None
        self._deltas, self._complete = 0, False
        self._native_output = None
        self._terminal_usage = None
        self._repeated_terminal_usage = False

    def headers_received(self):
        self._headers = self.clock()

    def text_delta(self, text: str):
        if not text or self._started is None:
            return
        self._last_text = self.clock()
        if self._first_text is None:
            self._first_text = self._last_text
        self._deltas += 1

    def response_finished(self, complete: bool):
        self._finished, self._complete = self.clock(), complete

    def native_output_usage(self, usage, *, choices):
        output = usage.get("completion_tokens")
        self._native_output = output if type(output) is int and output >= 0 else None
        # §1078: Chat gateways can report the same totals on a final choice
        # and again on the usage-only frame. Preserve both SDK and wire counts.
        counters = (usage.get("prompt_tokens"), output, usage.get("total_tokens"))
        if not all(type(value) is int and value >= 0 for value in counters):
            return
        if choices == [] and counters == self._terminal_usage:
            self._repeated_terminal_usage = True
        elif isinstance(choices, list) and any(
                isinstance(choice, dict) and choice.get("finish_reason") for choice in choices):
            self._terminal_usage = counters

    def snapshot(self, *, transport, usage, terminal_received, completion_status, native_output_required=False):
        def duration(start, end):
            return (end - start) * 1000 if start is not None and end is not None and end >= start else None
        # Match the existing native usage readers. A missing counter stays
        # unknown; never estimate from characters/deltas or add reasoning usage.
        usage = usage if isinstance(usage, dict) else {}
        key = ("candidatesTokenCount" if transport == "google_gemini_generate_content" else
            "completion_tokens" if "completion_tokens" in usage else "output_tokens")
        output = usage.get(key)
        if type(output) is not int or output < 0:
            output = None
        if native_output_required:
            output, key = self._native_output, "completion_tokens"
        limitations = []
        if self._repeated_terminal_usage:
            limitations.append("repeated_terminal_usage")
        if self._attempts != 1:
            limitations.append("multiple_http_attempts" if self._attempts else "http_request_unobserved")
        if not self._complete:
            limitations.append("response_eof_unconfirmed")
        if terminal_received is not True:
            limitations.append("protocol_terminal_unconfirmed")
        if completion_status not in {"complete", "tool_calls"}:
            limitations.append("response_not_complete")
        total_ms = duration(self._started, self._finished)
        if total_ms is None or total_ms <= 0:
            limitations.append("response_duration_unavailable")
        if output is None:
            limitations.append("output_usage_unavailable")
        eligible = not limitations
        if self._first_text is None:
            limitations.append("text_unobserved")
        # Multiple physical attempts cannot be combined into one measured
        # sample. Keep the count and native usage, not an ambiguous TTFT/rate.
        single = self._attempts == 1
        return {"schema_version": 1, "scope": "client_observed_text_stream", "clock": "perf_counter",
            "ttft_boundary": "first_nonempty_text_delta", "request_attempt_count": self._attempts,
            "headers_ms": duration(self._started, self._headers) if single else None,
            "ttft_ms": duration(self._started, self._first_text) if single else None,
            "text_span_ms": duration(self._first_text, self._last_text) if single else None,
            "response_tail_ms": duration(self._last_text, self._finished) if single else None,
            "response_total_ms": total_ms if single else None, "text_delta_count": self._deltas,
            "output_tokens": output, "output_usage_field": key if output is not None else None,
            "output_tokens_per_second": output * 1000 / total_ms if eligible else None,
            "token_rate_denominator": "request_to_response_eof", "limitations": limitations}
