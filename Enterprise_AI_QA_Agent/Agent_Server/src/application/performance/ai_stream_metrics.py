"""Summarize captured model stream samples within an explicit load-side window."""
from collections import Counter
import logging
import math
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError


logger = logging.getLogger(__name__)
MeasuredNumber = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
PositiveNumber = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
_KNOWN_LIMITATIONS = frozenset({
    "http_request_unobserved", "multiple_http_attempts", "response_eof_unconfirmed",
    "protocol_terminal_unconfirmed", "response_not_complete", "response_duration_unavailable",
    "output_usage_unavailable", "text_unobserved", "native_response_truncated", "native_stream_decode_failed",
})


class _Observation(BaseModel):
    model_config = ConfigDict(extra="allow")

    schema_version: StrictInt
    scope: Literal["client_observed_text_stream"]
    clock: Literal["perf_counter"]
    ttft_boundary: Literal["first_nonempty_text_delta"]
    token_rate_denominator: Literal["request_to_response_eof"]
    request_attempt_count: StrictInt = Field(ge=0)
    headers_ms: MeasuredNumber | None
    ttft_ms: MeasuredNumber | None
    text_span_ms: MeasuredNumber | None
    response_tail_ms: MeasuredNumber | None
    response_total_ms: MeasuredNumber | None
    text_delta_count: StrictInt = Field(ge=0)
    output_tokens: StrictInt | None = Field(ge=0)
    output_tokens_per_second: MeasuredNumber | None
    limitations: list[StrictStr]


class _Sample(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: StrictStr = Field(min_length=1)
    outcome: Literal["complete", "failed", "incomplete", "unknown"]
    performance: _Observation | None


class _Batch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: StrictInt
    observation_window_ms: PositiveNumber | None
    samples: list[_Sample]


def _distribution(values):
    # Same nearest-rank definition as test_live_postgres_concurrency._percentile;
    # unlike the course's demo, an empty measurement set stays unknown, not zero.
    ordered = sorted(values)
    return {"count": len(ordered), **{name: ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]
        if ordered else None for name, quantile in (("p50", .5), ("p95", .95), ("p99", .99))}}


def summarize_ai_stream_batch(value):
    """Read measurements only; never execute a workload or declare its SLA met.

    No upstream counterpart (checked: PerfResultParser/PerfReportBuilder,
    stream_performance_v1, local AI performance course, existing nearest-rank
    helper): the optional batch joins native samples to the domain report.
    Window duration belongs to the load producer, not summed request durations.
    """
    try:
        batch = _Batch.model_validate(value)
        if batch.schema_version != 1:
            raise ValueError("Unsupported AI stream batch version")
        samples, duplicates = {}, 0
        for sample in batch.samples:
            if sample.performance is not None and sample.performance.schema_version != 1:
                raise ValueError("Unsupported AI stream observation version")
            if sample.sample_id in samples:
                if samples[sample.sample_id] != sample:
                    raise ValueError("Conflicting AI stream sample identity")
                duplicates += 1
            else:
                samples[sample.sample_id] = sample
    except (ValidationError, ValueError) as exc:
        logger.warning("performance_ai_stream_batch_invalid", extra={"error_type": type(exc).__name__})
        # ValidationError can embed the entire source input. Neither error nor
        # chained traceback may publish model text/credentials from that input.
        raise ValueError("AI stream observation batch is invalid") from None

    outcomes = Counter(sample.outcome for sample in samples.values())
    exclusions, measured = Counter(), []
    for sample in samples.values():
        observation = sample.performance
        if sample.outcome != "complete":
            exclusions[sample.outcome] += 1
            continue
        if observation is None:
            exclusions["performance_unavailable"] += 1
            continue
        reasons = {reason if reason in _KNOWN_LIMITATIONS else "unrecognized_limitation"
            for reason in observation.limitations if reason != "text_unobserved"}
        if observation.request_attempt_count != 1:
            reasons.add("http_attempt_count_not_single")
        if observation.output_tokens is None:
            reasons.add("output_usage_unavailable")
        if not observation.response_total_ms or observation.output_tokens_per_second is None:
            reasons.add("completed_output_rate_unavailable")
        if not reasons:
            try:
                derived_rate = observation.output_tokens * 1000 / observation.response_total_ms
            except OverflowError:
                reasons.add("output_rate_inconsistent")
            else:
                if not math.isfinite(derived_rate) or not math.isclose(
                        derived_rate, observation.output_tokens_per_second, rel_tol=1e-9, abs_tol=1e-12):
                    reasons.add("output_rate_inconsistent")
        if reasons:
            exclusions.update(reasons)
        else:
            measured.append(observation)

    limitations = []
    window = batch.observation_window_ms
    if window is None:
        limitations.append("observation_window_unavailable")
    elif any(sample.response_total_ms > window for sample in measured):
        limitations.append("observation_window_inconsistent")
    count = len(samples)
    if not count:
        limitations.append("samples_unavailable")
    if exclusions:
        limitations.append("sample_measurements_partial")
    total_output = sum(sample.output_tokens for sample in measured) if measured else None
    # Known failed/incomplete/unknown samples are not successful output. This
    # is explicitly completed measured output, not all generated/billed tokens.
    throughput = (total_output * 1000 / window if total_output is not None and window is not None
        and "observation_window_inconsistent" not in limitations else None)
    summary = {"schema_version": 1, "scope": "client_observed_stream_batch",
        "status": "empty" if not count else "partial" if limitations else "complete",
        "percentile_method": "nearest_rank", "sample_count": count, "duplicate_count": duplicates,
        **{name + "_count": outcomes[name] for name in ("complete", "failed", "incomplete", "unknown")},
        "measured_complete_count": len(measured), "exclusion_reasons": dict(sorted(exclusions.items())),
        "error_rate": (outcomes["failed"] + outcomes["incomplete"]) / count
            if count and not outcomes["unknown"] else None,
        "observation_window_ms": window, "completed_output_tokens": total_output,
        "completed_output_tokens_per_second": throughput, "token_throughput_scope": "completed_measured_requests",
        "limitations": limitations}
    for name in ("headers_ms", "ttft_ms", "text_span_ms", "response_tail_ms", "response_total_ms"):
        summary[name] = _distribution([getattr(sample, name) for sample in measured if getattr(sample, name) is not None])
    summary["request_output_tokens_per_second"] = _distribution([
        sample.output_tokens * 1000 / sample.response_total_ms for sample in measured])
    logger.info("performance_ai_stream_batch_summarized", extra={"request_count": count,
        "performance_limitation_count": len(limitations)})
    return summary
