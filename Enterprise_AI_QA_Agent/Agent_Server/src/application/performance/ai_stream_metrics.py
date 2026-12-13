"""Summarize captured model stream samples within an explicit load-side window."""
from collections import Counter
import logging
import math
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StrictStr, ValidationError

from .ai_stream_sla import AIStreamSLA
from .ai_stream_load import AIStreamLoadStage


logger = logging.getLogger(__name__)
MeasuredNumber = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
PositiveNumber = Annotated[float, Field(strict=True, gt=0, allow_inf_nan=False)]
_KNOWN_LIMITATIONS = frozenset({
    "http_request_unobserved", "multiple_http_attempts", "response_eof_unconfirmed",
    "protocol_terminal_unconfirmed", "response_not_complete", "response_duration_unavailable",
    "output_usage_unavailable", "repeated_terminal_usage", "text_unobserved",
    "native_response_truncated", "native_stream_decode_failed",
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


class _CaseSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    project_id: StrictStr
    run_id: StrictStr
    run_item_id: StrictStr
    plan_id: StrictStr
    item_key: StrictStr
    case_id: StrictStr
    case_version_id: StrictStr
    context_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class _SampleTiming(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sample_id: StrictStr = Field(min_length=1)
    started_ms: MeasuredNumber
    completed_ms: MeasuredNumber


class _LoadStage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    concurrency: StrictInt = Field(ge=1)
    planned_requests: StrictInt = Field(ge=1)
    attempted_requests: StrictInt = Field(ge=0)
    status: Literal["completed", "stopped"]
    observation_window_ms: PositiveNumber
    ai_stream: dict
    duration_seconds: PositiveNumber | None = Field(default=None, exclude_if=lambda value: value is None)
    termination_reason: Literal["duration_elapsed", "request_limit_reached", "sample_unconfirmed"] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    sample_timings: list[_SampleTiming] | None = Field(default=None, exclude_if=lambda value: value is None)


class _Load(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: StrictInt
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    workload_id: UUID
    status: Literal["completed", "stopped"]
    planned_sample_count: StrictInt = Field(ge=1)
    attempted_sample_count: StrictInt = Field(ge=0)
    stages: list[_LoadStage] = Field(min_length=1)
    case_source: _CaseSource | None = None
    sla: AIStreamSLA | None = Field(default=None, exclude_if=lambda value: value is None)
    stage_plan: list[AIStreamLoadStage] | None = Field(default=None, exclude_if=lambda value: value is None)


def summarize_ai_stream_load(value, batch_value):
    """Project original stages with the same batch statistics, never a new load.

    The original Runner appends each stage's samples in order. Recompute its
    cached summary from that exact slice/window; contradictory persisted facts
    must not silently disappear or become a successful report.
    """
    reason, operation = "schema", "ai-stream-load"
    try:
        load, batch = _Load.model_validate(value), _Batch.model_validate(batch_value)
        operation = f"ai-stream:{load.workload_id}"
        reason = "version"
        windowed = load.sla is not None and load.sla.window_seconds is not None
        if (batch.schema_version != 1 or load.schema_version not in {1, 2, 3, 4}
                or load.schema_version == 1 and load.sla is not None
                or load.schema_version == 2 and load.sla is None
                or (load.schema_version in {3, 4}) != (load.stage_plan is not None)
                or (load.schema_version == 4) != windowed):
            raise ValueError("Unsupported AI stream load measurement version")
        if load.stage_plan is not None:
            if (not windowed and not any(stage.duration_seconds is not None for stage in load.stage_plan)
                    or len(load.stages) > len(load.stage_plan)
                    or sum(stage.requests for stage in load.stage_plan) != load.planned_sample_count
                    or load.status == "completed" and len(load.stages) != len(load.stage_plan)):
                raise ValueError("Duration stage plan differs from the original load")
        reason = "sample_identity_or_count"
        if (load.attempted_sample_count != len(batch.samples) or load.attempted_sample_count > load.planned_sample_count
                or len({sample.sample_id for sample in batch.samples}) != len(batch.samples)):
            raise ValueError("AI stream load sample counts disagree")
        offset, previous, stage_windows = 0, 0, []
        for index, stage in enumerate(load.stages):
            operation, reason = f"ai-stream:{load.workload_id}:{index}", "stage_capacity"
            if ((index == 0 and stage.concurrency != 1) or stage.concurrency <= previous
                    or stage.planned_requests < stage.concurrency or stage.attempted_requests > stage.planned_requests):
                raise ValueError("AI stream stage capacity disagrees")
            if load.stage_plan is not None:
                plan = load.stage_plan[index]
                if (stage.concurrency, stage.planned_requests, stage.duration_seconds) != (
                        plan.concurrency, plan.requests, plan.duration_seconds):
                    raise ValueError("AI stream measured stage differs from its frozen plan")
            elif stage.duration_seconds is not None or stage.termination_reason is not None:
                raise ValueError("AI stream duration requires its versioned frozen stage plan")
            selected = batch.samples[offset:offset + stage.attempted_requests]
            reason = "stage_summary"
            summary = summarize_ai_stream_batch({"schema_version": 1, "observation_window_ms": stage.observation_window_ms,
                "samples": [sample.model_dump(mode="json") for sample in selected]})
            if (len(selected) != stage.attempted_requests or summary != stage.ai_stream
                    or summary["sample_count"] != stage.attempted_requests):
                raise ValueError("AI stream stage measurements disagree")
            # Cached numeric values can compare equal across Python types.
            # Only the original sample-derived, typed summary is projected.
            stage.ai_stream = summary
            if windowed:
                from .ai_stream_windows import summarize_completion_windows
                stage_windows.append(summarize_completion_windows(stage, selected, window_seconds=load.sla.window_seconds))
            elif stage.sample_timings is not None:
                raise ValueError("AI stream sample timing requires its versioned window policy")
            reason = "stage_completion"
            if stage.duration_seconds is not None:
                if (stage.termination_reason is None
                        or stage.status == "completed" and (stage.termination_reason != "duration_elapsed"
                            or stage.observation_window_ms < stage.duration_seconds * 1000)
                        or stage.status == "stopped" and stage.termination_reason == "duration_elapsed"
                        or stage.termination_reason == "request_limit_reached" and stage.attempted_requests != stage.planned_requests
                        or stage.termination_reason == "sample_unconfirmed" and summary["status"] == "complete"):
                    raise ValueError("AI stream duration completion is unconfirmed")
            elif stage.termination_reason is not None:
                raise ValueError("Finite AI stream wave cannot claim a duration outcome")
            if stage.status == "completed" and (summary["status"] != "complete"
                    or stage.duration_seconds is None and stage.attempted_requests != stage.planned_requests):
                raise ValueError("AI stream completed stage is incomplete")
            if stage.status == "stopped" and index != len(load.stages) - 1:
                raise ValueError("AI stream load continued after stopping")
            offset += stage.attempted_requests
            previous = stage.concurrency
        reason = "load_completion"
        if offset != load.attempted_sample_count or sum(s.planned_requests for s in load.stages) > load.planned_sample_count:
            raise ValueError("AI stream load stages disagree with its total")
        if load.status == "completed" and (load.stage_plan is None and offset != load.planned_sample_count
                or any(s.status != "completed" for s in load.stages)):
            raise ValueError("AI stream completed load has unattempted work")
        result = load.model_dump(mode="json", exclude_none=True)
        if windowed:
            for index, windows in enumerate(stage_windows):
                result["stages"][index]["windows"] = windows
        result["unattempted_sample_count"] = load.planned_sample_count - offset
        return result
    except (ValidationError, ValueError) as exc:
        logger.warning("performance_ai_stream_load_measurement_invalid", extra={"error_type": type(exc).__name__,
            "operation_id": operation, "recovery_reason": reason})
        raise ValueError("AI stream load measurement is invalid") from None


def _distribution(values):
    # Same nearest-rank definition as test_live_postgres_concurrency._percentile;
    # unlike the course's demo, an empty measurement set stays unknown, not zero.
    ordered = sorted(values)
    return {"count": len(ordered), **{name: ordered[max(0, math.ceil(len(ordered) * quantile) - 1)]
        if ordered else None for name, quantile in (("p50", .5), ("p95", .95), ("p99", .99))}}


def summarize_ai_stream_batch(value, *, completion_window=False):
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
    elif not completion_window and any(sample.response_total_ms > window for sample in measured):
        limitations.append("observation_window_inconsistent")
    count = len(samples)
    if not count:
        limitations.append("samples_unavailable")
    if exclusions:
        limitations.append("sample_measurements_partial")
    total_output = sum(sample.output_tokens for sample in measured) if measured or completion_window else None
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
        "completed_output_tokens_per_second": throughput, "token_throughput_scope": (
            "completed_measured_requests_by_settlement_window" if completion_window else "completed_measured_requests"),
        "limitations": limitations}
    for name in ("headers_ms", "ttft_ms", "text_span_ms", "response_tail_ms", "response_total_ms"):
        summary[name] = _distribution([getattr(sample, name) for sample in measured if getattr(sample, name) is not None])
    summary["request_output_tokens_per_second"] = _distribution([
        sample.output_tokens * 1000 / sample.response_total_ms for sample in measured])
    logger.info("performance_ai_stream_batch_summarized", extra={"request_count": count,
        "performance_limitation_count": len(limitations)})
    return summary
