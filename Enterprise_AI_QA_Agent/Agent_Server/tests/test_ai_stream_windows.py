"""Frozen completion windows expose degradation hidden by whole-stage percentiles."""
from copy import deepcopy
from uuid import uuid4

import pytest

from src.application.performance.engine_adapter import RawMetrics
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from tests.test_ai_stream_metrics import sample
from tests.test_ai_stream_sla import criteria, frozen


def document(*, threshold=20):
    # Explicit deterministic time/cohort fixture, not captured supplier latency.
    samples = [sample(str(i), 50 if i == 99 else 10, 100, 3) for i in range(100)]
    from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
    summary = summarize_ai_stream_batch({"schema_version": 1, "observation_window_ms": 10_000, "samples": samples})
    sla = criteria(max_ttft_p99_ms=threshold, window_seconds=1, min_samples_per_window=1)
    load = {"schema_version": 4, "workload_id": str(uuid4()), "plan_sha256": "a"*64,
        "status": "completed", "planned_sample_count": 100, "attempted_sample_count": 100,
        "sla": sla, "stage_plan": [{"concurrency": 1, "requests": 100}],
        "stages": [{"concurrency": 1, "planned_requests": 100, "attempted_requests": 100,
            "status": "completed", "observation_window_ms": 10_000, "ai_stream": summary,
            "sample_timings": [{"sample_id": str(i), "started_ms": i*100, "completed_ms": (i+1)*100}
                for i in range(100)]}]}
    return RawMetrics(samples=100, raw_data={"ai_stream_load_v1": load,
        "ai_stream_observations_v1": {"schema_version": 1, "observation_window_ms": 10_000, "samples": samples}})


def build(raw):
    return PerfReportBuilder().build_ai_stream_load(PerfResultParser().parse(raw), run_id="original-windows")


def test_window_policy_is_frozen_and_requires_its_own_sample_floor():
    plan = frozen(sla=criteria(window_seconds=1, min_samples_per_window=2))
    assert plan.sla.window_seconds == 1 and plan.sla.min_samples_per_window == 2
    old = frozen(sla=criteria())
    assert "window_seconds" not in old.sla.model_dump(mode="json")
    for changes in ({"window_seconds": 1}, {"min_samples_per_window": 1},
            {"window_seconds": 0, "min_samples_per_window": 1},
            {"window_seconds": True, "min_samples_per_window": 1},
            {"window_seconds": float("inf"), "min_samples_per_window": 1}):
        with pytest.raises(ValueError):
            frozen(sla=criteria(**changes))


def test_a_late_bad_window_fails_when_whole_stage_p99_would_pass():
    report = build(document())
    stage = report.metrics.ai_stream_load["stages"][0]
    assert stage["ai_stream"]["ttft_ms"]["p99"] == 10
    assert report.verdict == "fail" and report.sla_result.passed is False
    assert any(v.metric == "ai_stream.stages.0.windows.9.ttft_ms.p99" and v.actual == 50
        for v in report.sla_result.violations)
    windows = stage["windows"]
    assert len(windows) == 10 and sum(w["ai_stream"]["sample_count"] for w in windows) == 100
    assert windows[0]["ai_stream"]["sample_count"] == 9  # Completion exactly at 1000 belongs to next window.
    assert windows[-1]["ai_stream"]["sample_count"] == 11  # The original EOF belongs to the last window.
    for content in (report.report_markdown, report.report_html):
        assert "结算完成窗口" in content and "窗口 10" in content


def test_completion_window_cannot_borrow_ttft_samples_from_other_windows():
    from tests.test_ai_stream_sla import refresh_stages

    raw = document(threshold=100)
    raw.raw_data["ai_stream_load_v1"]["sla"]["min_samples_per_window"] = 9
    assert build(raw).verdict == "pass"
    raw.raw_data["ai_stream_observations_v1"]["samples"][0]["performance"].update(
        ttft_ms=None, text_delta_count=0, text_span_ms=None, response_tail_ms=None, limitations=["text_unobserved"])
    refresh_stages({"raw_metrics": {"raw_data": raw.raw_data}})
    result = build(raw)
    stage = result.metrics.ai_stream_load["stages"][0]
    assert stage["ai_stream"]["ttft_ms"]["count"] == 99
    assert stage["windows"][0]["ai_stream"]["ttft_ms"]["count"] == 8
    assert result.verdict == "inconclusive"
    assert result.sla_result.missing_metrics == ["ai_stream.stages.0.windows.0.ttft_ms.count"]


def test_a_request_spanning_a_window_is_counted_once_by_original_completion():
    raw = document(threshold=100)
    batch = raw.raw_data["ai_stream_observations_v1"]
    batch["samples"] = [sample("long", 10, 1500, 6)]
    raw.samples = 1
    load = raw.raw_data["ai_stream_load_v1"]
    load.update(planned_sample_count=1, attempted_sample_count=1, stage_plan=[{"concurrency": 1, "requests": 1}])
    from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
    stage = load["stages"][0]
    stage.update(planned_requests=1, attempted_requests=1, sample_timings=[{
        "sample_id": "long", "started_ms": 0, "completed_ms": 1500}],
        ai_stream=summarize_ai_stream_batch(batch))
    report = build(raw)
    windows = report.metrics.ai_stream_load["stages"][0]["windows"]
    assert windows[0]["ai_stream"]["completed_output_tokens_per_second"] == 0
    assert windows[1]["ai_stream"]["completed_output_tokens_per_second"] == 6
    assert windows[1]["ai_stream"]["response_total_ms"]["p99"] == 1500
    assert windows[1]["ai_stream"]["status"] == "complete"
    assert report.verdict == "inconclusive" and report.sla_result.passed is None
    assert "ai_stream.stages.0.windows.0.measured_complete_count" in report.sla_result.missing_metrics


@pytest.mark.parametrize("damage", ["missing_time", "duplicate", "foreign_id", "end_before_start", "beyond_eof",
    "short_span", "downgrade", "bool", "nan", "negative", "cached_windows"])
def test_window_projections_require_complete_original_sample_timing(damage):
    raw = document()
    load = raw.raw_data["ai_stream_load_v1"]
    times = load["stages"][0]["sample_timings"]
    if damage == "missing_time": times.pop()
    elif damage == "duplicate": times[1] = deepcopy(times[0])
    elif damage == "foreign_id": times[0]["sample_id"] = "foreign"
    elif damage == "end_before_start": times[0].update(started_ms=200)
    elif damage == "beyond_eof": times[-1]["completed_ms"] = 10_001
    elif damage == "short_span": times[0]["completed_ms"] = 1
    elif damage == "downgrade": load["schema_version"] = 2
    elif damage == "bool": times[0]["started_ms"] = True
    elif damage == "nan": times[0]["completed_ms"] = float("nan")
    elif damage == "negative": times[0]["started_ms"] = -1
    else: load["stages"][0]["windows"] = [{"status": "passed"}]
    with pytest.raises(ValueError, match="AI stream load measurement is invalid"):
        build(raw)


def test_returned_window_cache_cannot_replace_original_timings_in_history():
    from tests.test_ai_stream_history import original_job, project
    from src.application.runtime.tool_job_service import ToolJobService
    raw = document(threshold=100)
    # Adapt the same explicit fixture to the existing original-job constructor.
    from tests.test_ai_stream_stage_report import captured
    original = captured()
    original["raw_metrics"] = {**original["raw_metrics"], "samples": raw.samples, "raw_data": raw.raw_data}
    load = raw.raw_data["ai_stream_load_v1"]
    original["plan_sha256"] = load["plan_sha256"]
    load["case_source"] = original["case_source"]
    job, measured, owner = original_job(original)
    assert project(job, measured, owner)["verdict"] == "pass"
    job.output_payload["metrics"]["ai_stream_load"]["stages"][0]["windows"][0]["ai_stream"]["ttft_ms"]["p99"] = 999
    job.metadata["tool_output_observation"]["output_hash"] = ToolJobService._output_hash(job.output_payload)
    with pytest.raises(ValueError, match="AI stream history source is invalid"):
        project(job, measured, owner)


def test_long_empty_intervals_are_preserved_without_expanding_every_empty_window():
    raw = document(threshold=100)
    load = raw.raw_data["ai_stream_load_v1"]
    load["sla"]["window_seconds"] = .01
    # 100 occupied cohorts among 1000 windows: empties must retain their exact
    # count and bounds without manufacturing request samples or huge reports.
    report = build(raw)
    windows = report.metrics.ai_stream_load["stages"][0]["windows"]
    assert sum(w["window_count"] for w in windows) == 1000
    assert len(windows) <= 201
    assert sum(w["ai_stream"]["sample_count"] for w in windows) == 100
    assert any(w["window_count"] > 1 and w["ai_stream"]["sample_count"] == 0 for w in windows)
    assert report.verdict == "inconclusive"


def test_a_window_below_original_float_clock_precision_is_explicitly_rejected():
    raw = document()
    raw.raw_data["ai_stream_load_v1"]["sla"]["window_seconds"] = 1e-300
    with pytest.raises(ValueError, match="AI stream load measurement is invalid"):
        build(raw)
