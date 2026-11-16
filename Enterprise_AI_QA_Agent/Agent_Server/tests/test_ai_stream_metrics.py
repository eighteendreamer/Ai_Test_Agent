"""AI sample distributions join performance reports without fabricating success."""
from copy import deepcopy

import pytest

from src.application.model_clients.stream_performance import StreamPerformanceObservation
from src.application.performance.engine_adapter import RawMetrics
from src.modes.performance_testing_mode.plan_state import PerfPlan, PerfRun
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser


def sample(identity, ttft, total, output):
    times = iter([0, .001, ttft / 1000, total / 1000])
    observed = StreamPerformanceObservation(clock=lambda: next(times))
    observed.request_started()
    observed.headers_received()
    observed.text_delta("synthetic text")
    observed.response_finished(True)
    performance = observed.snapshot(transport="openai_chat_completions", usage={"completion_tokens": output},
        terminal_received=True, completion_status="complete")
    return {"sample_id": identity, "outcome": "complete", "performance": performance}


def batch(samples, window=1000):
    return {"schema_version": 1, "observation_window_ms": window, "samples": samples}


def parsed(value):
    return PerfResultParser().parse(RawMetrics(samples=3, throughput_tps=3, p95_ms=40, p99_ms=40,
        error_rate=0, raw_data={"ai_stream_observations_v1": value}))


def test_native_samples_keep_nearest_rank_distributions_and_window_throughput():
    value = batch([sample("one", 10, 100, 3), sample("two", 20, 200, 5), sample("three", 40, 400, 7)])
    original = deepcopy(value)
    summary = parsed(value).metrics.model_dump().get("ai_stream")
    assert summary is not None, "Performance reports discard native stream measurements"
    assert summary["status"] == "complete" and summary["sample_count"] == summary["measured_complete_count"] == 3
    assert summary["percentile_method"] == "nearest_rank"
    assert summary["ttft_ms"] == {"count": 3, "p50": 20, "p95": 40, "p99": 40}
    assert summary["response_total_ms"] == {"count": 3, "p50": 200, "p95": 400, "p99": 400}
    assert summary["headers_ms"]["p50"] == 1 and summary["text_span_ms"]["p99"] == 0
    assert summary["response_tail_ms"]["p95"] == pytest.approx(360)
    assert summary["completed_output_tokens"] == 15 and summary["completed_output_tokens_per_second"] == 15
    assert summary["token_throughput_scope"] == "completed_measured_requests"
    assert summary["error_rate"] == 0 and value == original


def test_failed_unknown_and_missing_usage_remain_visible_and_zero_stays_measured():
    missing = sample("missing", 20, 100, None)
    value = batch([sample("zero", 10, 100, 0), missing,
        {"sample_id": "failed", "outcome": "failed", "performance": None},
        {"sample_id": "incomplete", "outcome": "incomplete", "performance": None},
        {"sample_id": "unknown", "outcome": "unknown", "performance": None}])
    summary = parsed(value).metrics.model_dump().get("ai_stream")
    assert summary is not None
    assert summary["status"] == "partial" and summary["sample_count"] == 5
    assert (summary["complete_count"], summary["failed_count"], summary["incomplete_count"], summary["unknown_count"]) == (2, 1, 1, 1)
    assert summary["measured_complete_count"] == 1 and summary["error_rate"] is None
    assert summary["completed_output_tokens"] == 0 and summary["completed_output_tokens_per_second"] == 0
    assert summary["ttft_ms"] == {"count": 1, "p50": 10, "p95": 10, "p99": 10}
    assert summary["exclusion_reasons"]["output_usage_unavailable"] == 1
    report = PerfReportBuilder().build(parsed(value), PerfPlan(plan_id="ai"), PerfRun(run_id="ai", status="completed"))
    assert report.verdict == "inconclusive"


def test_exact_duplicate_is_not_counted_again_and_conflicting_identity_rejects():
    one = sample("stable-call", 10, 100, 3)
    summary = parsed(batch([one, deepcopy(one)])).metrics.model_dump().get("ai_stream")
    assert summary is not None
    assert summary["sample_count"] == 1 and summary["duplicate_count"] == 1
    assert summary["completed_output_tokens"] == 3
    conflict = deepcopy(one)
    conflict["outcome"] = "unknown"
    with pytest.raises(ValueError, match="AI stream observation batch is invalid"):
        parsed(batch([one, conflict]))


@pytest.mark.parametrize("window", [None])
def test_missing_batch_window_never_uses_average_request_rates_as_system_throughput(window):
    summary = parsed(batch([sample("one", 10, 100, 3)], window)).metrics.model_dump().get("ai_stream")
    assert summary is not None
    assert summary["completed_output_tokens_per_second"] is None
    assert "observation_window_unavailable" in summary["limitations"]
    assert summary["request_output_tokens_per_second"]["p50"] == 30


@pytest.mark.parametrize("damage", ["version", "window-zero", "window-bool", "window-nan", "outcome",
    "duration-nan", "output-bool", "attempts-bool"])
def test_malformed_ai_batch_cannot_be_silently_ignored_or_leak_raw_input(damage, caplog):
    value = batch([sample("private-sample-input", 10, 100, 3)])
    if damage == "version": value["schema_version"] = 2
    elif damage == "window-zero": value["observation_window_ms"] = 0
    elif damage == "window-bool": value["observation_window_ms"] = True
    elif damage == "window-nan": value["observation_window_ms"] = float("nan")
    elif damage == "outcome": value["samples"][0]["outcome"] = "private-bad-outcome"
    elif damage == "duration-nan": value["samples"][0]["performance"]["response_total_ms"] = float("nan")
    elif damage == "output-bool": value["samples"][0]["performance"]["output_tokens"] = True
    else: value["samples"][0]["performance"]["request_attempt_count"] = True
    with pytest.raises(ValueError, match="AI stream observation batch is invalid") as failure:
        parsed(value)
    assert "private-" not in str(failure.value) and "private-" not in caplog.text
    assert "performance_ai_stream_batch_invalid" in caplog.messages


def test_legacy_metrics_stay_unchanged_and_ai_report_is_explicitly_separate():
    legacy = PerfResultParser().parse(RawMetrics(samples=1, p95_ms=10, p99_ms=10, error_rate=0))
    assert "ai_stream" not in legacy.metrics.model_dump()
    value = parsed(batch([sample("one", 10, 100, 3)]))
    report = PerfReportBuilder().build(value, PerfPlan(plan_id="ai"), PerfRun(run_id="ai", status="completed"))
    assert report.verdict == "baseline"
    assert "AI 流式观测" in report.report_markdown and "AI 流式观测" in report.report_html
    assert "TTFT P95" in report.report_markdown and "完成请求输出" in report.report_markdown
    assert "nearest_rank" in report.report_html and "private-" not in report.report_html
    regression = PerfReportBuilder().build(value, PerfPlan(plan_id="ai", run_intent="regression"),
        PerfRun(run_id="ai", status="completed"))
    assert regression.verdict == "inconclusive", "AI SLA is not frozen, so HTTP pass cannot authorize AI regression pass"


def test_unknown_limitation_is_counted_without_publishing_its_untrusted_text():
    value = sample("one", 10, 100, 3)
    value["performance"]["limitations"] = ["private-untrusted-<script>body</script>"]
    value["performance"]["output_tokens_per_second"] = None
    result = parsed(batch([value]))
    summary = result.metrics.ai_stream
    assert summary is not None and summary["status"] == "partial"
    assert summary["exclusion_reasons"]["unrecognized_limitation"] == 1
    report = PerfReportBuilder().build(result, PerfPlan(), PerfRun(status="completed"))
    assert "private-untrusted" not in report.model_dump_json()
    assert report.verdict == "inconclusive"


def test_inconsistent_derived_rate_is_not_a_completed_measurement():
    value = sample("one", 10, 100, 3)
    value["performance"]["output_tokens_per_second"] = 999
    summary = parsed(batch([value])).metrics.ai_stream
    assert summary is not None and summary["status"] == "partial"
    assert summary["completed_output_tokens"] is None and summary["measured_complete_count"] == 0
    assert summary["exclusion_reasons"]["output_rate_inconsistent"] == 1


@pytest.mark.parametrize("reason,attempts", [("protocol_terminal_unconfirmed", 1), ("multiple_http_attempts", 2)])
def test_partial_or_multi_attempt_samples_do_not_enter_distributions(reason, attempts):
    value = sample("one", 10, 100, 3)
    value["performance"].update(request_attempt_count=attempts, output_tokens_per_second=None, limitations=[reason])
    summary = parsed(batch([value])).metrics.ai_stream
    assert summary["status"] == "partial" and summary["measured_complete_count"] == 0
    assert summary["ttft_ms"] == {"count": 0, "p50": None, "p95": None, "p99": None}
    assert summary["exclusion_reasons"][reason] == 1


def test_tool_only_stream_preserves_usage_without_a_text_ttft():
    value = sample("tool", 10, 100, 3)
    value["performance"].update(ttft_ms=None, text_span_ms=None, response_tail_ms=None, text_delta_count=0,
        limitations=["text_unobserved"])
    summary = parsed(batch([value])).metrics.ai_stream
    assert summary["status"] == "complete" and summary["completed_output_tokens"] == 3
    assert summary["ttft_ms"] == {"count": 0, "p50": None, "p95": None, "p99": None}
    assert summary["response_total_ms"]["count"] == 1


def test_empty_or_inconsistent_window_stays_inconclusive():
    empty = parsed(batch([]))
    assert empty.metrics.ai_stream["status"] == "empty"
    assert empty.metrics.ai_stream["completed_output_tokens"] is None and empty.metrics.ai_stream["error_rate"] is None
    value = parsed(batch([sample("one", 10, 100, 3)], 50))
    assert value.metrics.ai_stream["completed_output_tokens_per_second"] is None
    assert "observation_window_inconsistent" in value.metrics.ai_stream["limitations"]
    assert PerfReportBuilder().build(empty, PerfPlan(), PerfRun(status="completed")).verdict == "inconclusive"


def test_known_failures_have_an_error_rate_and_completed_output_is_labeled():
    summary = parsed(batch([sample("one", 10, 100, 3),
        {"sample_id": "failed", "outcome": "failed", "performance": None}])).metrics.ai_stream
    assert summary["error_rate"] == .5 and summary["status"] == "partial"
    assert summary["completed_output_tokens_per_second"] == 3
    assert summary["token_throughput_scope"] == "completed_measured_requests"


@pytest.mark.parametrize("total,output", [(1e-300, 10**400), (1e-300, 10**100)])
def test_numeric_overflow_never_escapes_as_infinite_report_metric(total, output):
    value = sample("one", 10, 100, 3)
    value["performance"].update(response_total_ms=total, output_tokens=output, output_tokens_per_second=1)
    summary = parsed(batch([value])).metrics.ai_stream
    assert summary["status"] == "partial" and summary["completed_output_tokens_per_second"] is None
    assert summary["exclusion_reasons"]["output_rate_inconsistent"] == 1


def test_ai_regression_without_frozen_sla_cannot_pass_formal_verification():
    from tests.test_case_execution_verification import _performance_context, _performance_output, _verify

    report = PerfReportBuilder().build(parsed(batch([sample("one", 10, 100, 3)])),
        PerfPlan(run_intent="regression"), PerfRun(run_id="ai", status="completed"))
    verified = _verify("performance-test-runner", _performance_output(
        verdict=report.verdict, metrics=report.metrics.model_dump(), sla_result=report.sla_result.model_dump(),
        engine_threshold_crosscheck=report.engine_threshold_crosscheck.model_dump()),
        context_bundle=_performance_context({"kind": "p95_ms", "expected": 100}))
    assert verified.status.value == "partial" and verified.passed_count == 0
