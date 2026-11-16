"""Original Worker measurements must reach the shared stage report projection."""
from copy import deepcopy
import json
from pathlib import Path
import traceback

import pytest

from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
from src.application.performance.engine_adapter import RawMetrics
from src.modes.performance_testing_mode.plan_state import PerfMetrics, PerfReport
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser


def captured():
    path = Path(__file__).with_name("fixtures") / "ai_stream_stage_report_v1.json"
    return json.loads(path.read_text(encoding="utf-8"))["document"]


def parse(document):
    return PerfResultParser().parse(RawMetrics(**document["raw_metrics"]))


def test_actual_stage_measurements_survive_parser_and_metrics_roundtrip():
    document = captured()
    original = deepcopy(document)
    metrics = parse(document).metrics
    load = metrics.model_dump().get("ai_stream_load")
    assert load is not None, "Parser discarded the actual Worker stage measurements"
    raw = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
    assert load["workload_id"] == raw["workload_id"] and load["plan_sha256"] == document["plan_sha256"]
    assert load["planned_sample_count"] == load["attempted_sample_count"] == 3
    assert load["unattempted_sample_count"] == 0
    assert load["case_source"] == document["case_source"]
    assert [stage["concurrency"] for stage in load["stages"]] == [1, 2]
    assert [stage["ai_stream"] for stage in load["stages"]] == [stage["ai_stream"] for stage in raw["stages"]]
    assert [stage["ai_stream"]["completed_output_tokens"] for stage in load["stages"]] == [3, 6]
    assert metrics.throughput_tps is None and metrics.p95_ms is None
    assert PerfMetrics.model_validate_json(metrics.model_dump_json()) == metrics
    assert document == original


def test_sdk_report_has_stages_and_shared_artifacts_without_a_fake_http_engine():
    parsed = parse(captured())
    builder = PerfReportBuilder()
    report = builder.build_ai_stream_load(parsed, run_id="original-tool-job")
    assert report.verdict == "baseline" and report.execution_status == "completed"
    assert report.run_id == "original-tool-job" and report.engine_exit_code is None
    assert report.request_validation["status"] == "not_requested"
    for content in (report.report_markdown, report.report_html):
        assert "AI 逐级负载" in content and "阶段 1" in content and "阶段 2" in content
        assert "TTFT P95" in content and "总耗时 P99" in content and "Token" in content
        assert "未冻结" in content and "k6" not in content and "jmeter" not in content
    output = builder.output(report)
    assert output["verdict"] == "baseline" and output["metrics_persistence"]["status"] == "not_configured"
    artifacts = {item["type"]: item["content"] for item in output["artifacts"]}
    assert set(artifacts) == {"performance_report_markdown", "performance_report_html", "performance_metrics_json"}
    assert artifacts["performance_report_markdown"] == report.report_markdown
    assert artifacts["performance_report_html"] == report.report_html
    assert json.loads(artifacts["performance_metrics_json"])["metrics"] == report.metrics.model_dump()
    assert PerfReport.model_validate_json(report.model_dump_json()) == report


def test_stopped_load_keeps_unattempted_work_visible_and_never_becomes_a_baseline():
    # A fault variant of the actual source, not a claim of a live HTTP failure.
    document = captured()
    raw = document["raw_metrics"]["raw_data"]
    load = raw["ai_stream_load_v1"]
    raw["ai_stream_observations_v1"]["samples"] = raw["ai_stream_observations_v1"]["samples"][:1]
    raw["ai_stream_observations_v1"]["samples"][0].update(outcome="failed", performance=None)
    load.update(status="stopped", attempted_sample_count=1, stages=load["stages"][:1])
    stage = load["stages"][0]
    stage.update(status="stopped", attempted_requests=1)
    stage["ai_stream"] = summarize_ai_stream_batch({"schema_version": 1,
        "observation_window_ms": stage["observation_window_ms"], "samples": raw["ai_stream_observations_v1"]["samples"]})
    document["raw_metrics"]["samples"] = 1
    report = PerfReportBuilder().build_ai_stream_load(parse(document), run_id="stopped-job")
    assert report.verdict == "inconclusive" and report.metrics.ai_stream_load["unattempted_sample_count"] == 2
    assert len(report.metrics.ai_stream_load["stages"]) == 1
    assert "未启动请求" in report.report_markdown and "stopped" in report.report_html
    assert report.metrics.ai_stream_load["stages"][0]["ai_stream"]["failed_count"] == 1


@pytest.mark.parametrize("damage", ["version", "bool_version", "attempts", "planned", "concurrency", "window",
    "cached_summary", "missing_batch", "source_private", "unknown_private"])
def test_stage_projection_rejects_inconsistent_captured_source_without_leaking_input(damage, caplog):
    document = captured()
    raw = document["raw_metrics"]["raw_data"]
    load = raw["ai_stream_load_v1"]
    marker = "PRIVATE_STAGE_REPORT_INPUT"
    if damage == "version": load["schema_version"] = 2
    elif damage == "bool_version": load["schema_version"] = True
    elif damage == "attempts": load["attempted_sample_count"] = 4
    elif damage == "planned": load["planned_sample_count"] = 1
    elif damage == "concurrency": load["stages"][1]["concurrency"] = 1
    elif damage == "window": load["stages"][0]["observation_window_ms"] *= 2
    elif damage == "cached_summary": load["stages"][0]["ai_stream"]["completed_output_tokens"] += 1
    elif damage == "missing_batch": raw.pop("ai_stream_observations_v1")
    elif damage == "source_private": load["case_source"]["private_request"] = marker
    else: load["private_request"] = marker
    with pytest.raises(ValueError, match="AI stream load measurement is invalid") as error:
        parse(document)
    assert marker not in "".join(traceback.format_exception(error.type, error.value, error.tb)) + caplog.text


def test_old_aggregate_only_metrics_do_not_gain_fabricated_stages():
    document = captured()
    document["raw_metrics"]["raw_data"].pop("ai_stream_load_v1")
    metrics = parse(document).metrics
    assert metrics.model_dump().get("ai_stream_load") is None
    assert "ai_stream_load" not in metrics.model_dump()


def test_one_sample_identity_cannot_be_counted_in_two_stages():
    document = captured()
    raw = document["raw_metrics"]["raw_data"]
    samples = raw["ai_stream_observations_v1"]["samples"]
    samples[1] = deepcopy(samples[0])
    stage = raw["ai_stream_load_v1"]["stages"][1]
    stage["ai_stream"] = summarize_ai_stream_batch({"schema_version": 1,
        "observation_window_ms": stage["observation_window_ms"], "samples": samples[1:]})
    with pytest.raises(ValueError, match="AI stream load measurement is invalid"):
        parse(document)


def test_stage_report_values_come_from_samples_instead_of_cached_python_equality():
    document = captured()
    cached = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["stages"][0]["ai_stream"]
    cached["sample_count"] = True  # Python considers True equal to the original count 1.
    projected = parse(document).metrics.ai_stream_load["stages"][0]["ai_stream"]
    assert type(projected["sample_count"]) is int and projected["sample_count"] == 1
    assert document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["stages"][0]["ai_stream"]["sample_count"] is True
