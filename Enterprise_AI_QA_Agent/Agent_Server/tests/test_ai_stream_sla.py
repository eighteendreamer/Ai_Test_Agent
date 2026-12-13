"""Frozen AI stage criteria consume original measurements, never HTTP proxies."""
from copy import deepcopy
import json

import pytest

from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.schemas.model_config import ModelInvocationRequest
from tests.test_ai_stream_stage_report import captured, parse
from tests.test_framework_chat_models import _config, _model_runtime


def criteria(**changes):
    return {"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0, **changes}


def frozen(**changes):
    config = _config("openai_chat_completions", "http://127.0.0.1:1/v1")
    return AIStreamLoadPlan.freeze(model_runtime=_model_runtime(config), model_key=config.key,
        request=ModelInvocationRequest(system_prompt="fixture", messages=[]),
        stages=(AIStreamLoadStage(concurrency=1, requests=1),), **changes)


def measurement(sla):
    # Explicit criterion/fault variants of the preserved real §490 sample.
    # These are report tests, not a new supplier or Runner execution.
    document = captured()
    load = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
    load.update(schema_version=2, sla=deepcopy(sla))
    return document


def report(sla):
    return PerfReportBuilder().build_ai_stream_load(parse(measurement(sla)), run_id="original-measurement")


def test_reviewed_ai_sla_is_detached_and_part_of_frozen_plan_identity():
    source = criteria(max_ttft_p95_ms=100)
    plan = frozen(sla=source)
    original = plan.model_dump_json()
    source["max_ttft_p95_ms"] = 1
    assert plan.sla.max_ttft_p95_ms == 100 and plan.model_dump_json() == original
    assert AIStreamLoadPlan.model_validate_json(original).fingerprint == plan.fingerprint
    changed = json.loads(original)
    changed["sla"]["max_ttft_p95_ms"] = 101
    assert AIStreamLoadPlan.model_validate(changed).fingerprint != plan.fingerprint
    with pytest.raises(ValueError):
        plan.sla.max_ttft_p95_ms = 1


def test_legacy_plan_does_not_gain_a_null_sla_or_change_its_fingerprint():
    plan = frozen()
    value = plan.model_dump(mode="json")
    assert "sla" not in value
    assert AIStreamLoadPlan.model_validate(value).model_dump(mode="json") == value


def test_original_stage_measurements_can_pass_only_their_frozen_ai_criteria():
    actual = report(criteria(max_ttft_p95_ms=100_000, max_response_total_p99_ms=100_000))
    assert actual.run_intent == "regression" and actual.verdict == "pass"
    assert actual.sla_result.scope == "ai_stream_stages" and actual.sla_result.passed is True
    assert actual.sla_result.violations == actual.sla_result.missing_metrics == []
    assert actual.metrics.p95_ms is actual.metrics.throughput_tps is None
    assert "已冻结" in actual.report_markdown and "已冻结" in actual.report_html
    assert "未冻结" not in actual.report_markdown + actual.report_html


def test_each_stage_must_meet_the_frozen_minimum_measurement_count():
    actual = report(criteria(min_samples_per_stage=2))
    assert actual.verdict == "inconclusive" and actual.sla_result.passed is None
    assert "ai_stream.stages.0.measured_complete_count" in actual.sla_result.missing_metrics


def test_known_low_stage_token_throughput_fails_without_using_request_rates():
    original = parse(captured()).metrics.ai_stream_load
    threshold = max(s["ai_stream"]["completed_output_tokens_per_second"] for s in original["stages"]) + 1
    actual = report(criteria(min_completed_output_tokens_per_second=threshold))
    assert actual.verdict == "fail" and actual.sla_result.passed is False
    assert {v.metric for v in actual.sla_result.violations} == {
        f"ai_stream.stages.{i}.completed_output_tokens_per_second" for i in (0, 1)}
    assert all(v.actual < v.threshold for v in actual.sla_result.violations)
    assert " < " in actual.report_markdown


@pytest.mark.parametrize("criterion,metric,quantile", [
    ("max_ttft_p95_ms", "ttft_ms", "p95"), ("max_ttft_p99_ms", "ttft_ms", "p99"),
    ("max_response_total_p95_ms", "response_total_ms", "p95"),
    ("max_response_total_p99_ms", "response_total_ms", "p99"),
    ("max_error_rate", "error_rate", None),
    ("min_completed_output_tokens_per_second", "completed_output_tokens_per_second", None)])
def test_each_frozen_numeric_boundary_is_inclusive(criterion, metric, quantile):
    stages = parse(captured()).metrics.ai_stream_load["stages"]
    values = [s["ai_stream"][metric][quantile] if quantile is not None else s["ai_stream"][metric] for s in stages]
    boundary = min(values) if criterion.startswith("min_") else max(values)
    actual = report(criteria(**{criterion: boundary}))
    assert actual.verdict == "pass" and actual.sla_result.passed is True


def refresh_stages(document):
    raw = document["raw_metrics"]["raw_data"]
    offset = 0
    for stage in raw["ai_stream_load_v1"]["stages"]:
        samples = raw["ai_stream_observations_v1"]["samples"][offset:offset + stage["attempted_requests"]]
        stage["ai_stream"] = summarize_ai_stream_batch({"schema_version": 1,
            "observation_window_ms": stage["observation_window_ms"], "samples": samples})
        offset += stage["attempted_requests"]


def mixed_measurement(sla):
    # §490 text sample plus the public timing/counters of §1228's local
    # tool-only response (object SHA256 85d235a9…). One derived test cohort.
    document = measurement(sla)
    raw = document["raw_metrics"]["raw_data"]
    document["raw_metrics"]["samples"] = 2
    load = raw["ai_stream_load_v1"]
    load.update(planned_sample_count=2, attempted_sample_count=2, stages=load["stages"][:1])
    load["stages"][0].update(planned_requests=2, attempted_requests=2)
    batch = raw["ai_stream_observations_v1"]
    batch["samples"] = batch["samples"][:2]
    batch["samples"][1]["performance"].update(headers_ms=3.9393000188283622,
        response_total_ms=5.58570004068315, output_tokens_per_second=537.0857686860481,
        ttft_ms=None, text_span_ms=None, response_tail_ms=None, text_delta_count=0,
        limitations=["text_unobserved"])
    refresh_stages(document)
    return document


@pytest.mark.parametrize("limits,verdict", [
    ({"max_ttft_p95_ms": 1000}, "inconclusive"),
    ({"max_ttft_p99_ms": 1000}, "inconclusive"),
    ({"max_ttft_p95_ms": 1000, "max_ttft_p99_ms": 1000}, "inconclusive"),
    ({"max_ttft_p95_ms": 1000, "max_response_total_p99_ms": 0}, "fail"),
    ({"max_response_total_p95_ms": 1000, "min_completed_output_tokens_per_second": 1}, "pass"),
])
def test_percentile_floor_uses_its_own_valid_samples_in_reports_and_history(limits, verdict):
    from tests.test_ai_stream_history import original_job, project

    document = mixed_measurement(criteria(min_samples_per_stage=2, **limits))
    result = PerfReportBuilder().build_ai_stream_load(parse(document), run_id=document["tool_job_id"])
    summary = result.metrics.ai_stream_load["stages"][0]["ai_stream"]
    assert summary["measured_complete_count"] == summary["response_total_ms"]["count"] == 2
    assert summary["ttft_ms"]["count"] == 1 and summary["completed_output_tokens"] == 6
    assert result.verdict == verdict
    expected = [] if verdict == "pass" else ["ai_stream.stages.0.ttft_ms.count"]
    assert result.sla_result.missing_metrics == expected
    for key in expected:
        assert key in result.report_markdown and key in result.report_html
    job, raw, owner = original_job(document)
    assert project(job, raw, owner)["verdict"] == verdict


@pytest.mark.parametrize("original_pass", [False, True])
def test_original_sla_history_preserves_valid_shortfall_and_rejects_false_pass(original_pass):
    from src.application.runtime.tool_job_service import ToolJobService
    from tests.test_ai_stream_history import original_job, project

    sample = mixed_measurement if original_pass else measurement
    job, raw, owner = original_job(sample(criteria(min_samples_per_stage=2, max_ttft_p95_ms=1000)))
    # Pre-§1230 judgment on the same measurements, including its observed hash.
    output = job.output_payload
    output["verdict"] = "pass" if original_pass else "inconclusive"
    output["sla_result"].update(passed=True if original_pass else None,
        missing_metrics=[] if original_pass else ["ai_stream.stages.0.measured_complete_count"])
    job.metadata["tool_output_observation"]["output_hash"] = ToolJobService._output_hash(output)
    before = deepcopy(job)
    if original_pass:
        with pytest.raises(ValueError, match="AI stream history source is invalid"):
            project(job, raw, owner)
    else:
        assert project(job, raw, owner)["verdict"] == "inconclusive"
    assert job == before


def test_tool_only_measurement_cannot_pass_a_text_ttft_criterion():
    document = measurement(criteria(max_ttft_p95_ms=1000))
    for sample in document["raw_metrics"]["raw_data"]["ai_stream_observations_v1"]["samples"]:
        sample["performance"].update(ttft_ms=None, text_span_ms=None, response_tail_ms=None,
            text_delta_count=0, limitations=["text_unobserved"])
    refresh_stages(document)
    actual = PerfReportBuilder().build_ai_stream_load(parse(document), run_id="tool-only")
    assert actual.verdict == "inconclusive" and actual.sla_result.passed is None
    assert {f"ai_stream.stages.{i}.ttft_ms.p95" for i in (0, 1)} <= set(actual.sla_result.missing_metrics)


@pytest.mark.parametrize("outcome,expected", [("failed", "fail"), ("unknown", "inconclusive")])
def test_stopped_or_unknown_samples_preserve_known_violation_and_missing_measurement(outcome, expected):
    document = measurement(criteria())
    raw = document["raw_metrics"]["raw_data"]
    raw["ai_stream_observations_v1"]["samples"] = [
        {**raw["ai_stream_observations_v1"]["samples"][0], "outcome": outcome, "performance": None}]
    load = raw["ai_stream_load_v1"]
    load.update(status="stopped", attempted_sample_count=1, stages=load["stages"][:1])
    load["stages"][0].update(status="stopped", attempted_requests=1)
    document["raw_metrics"]["samples"] = 1
    refresh_stages(document)
    actual = PerfReportBuilder().build_ai_stream_load(parse(document), run_id="stopped")
    assert actual.verdict == expected
    assert actual.sla_result.passed is (False if outcome == "failed" else None)
    assert "ai_stream.unattempted_or_stopped_work" in actual.sla_result.missing_metrics


def test_release_inventory_registers_ai_sla_result_and_measurement_readers():
    from src.application.performance.ai_stream_load import ai_stream_performance_material_schemas

    formats = ai_stream_performance_material_schemas()
    assert "sla" in formats["load_plan"]["properties"]
    assert "sla" in formats["load_measurement"]["properties"]
    assert "scope" in formats["sla_result"]["properties"]


def test_history_cannot_downgrade_an_inline_reviewed_sla_to_a_legacy_probe():
    from tests.test_ai_stream_history import original_job, project

    plan = AIStreamLoadPlan.model_validate({**frozen(sla=criteria()).model_dump(mode="json"),
        "stages": [{"concurrency": 1, "requests": 1}, {"concurrency": 2, "requests": 2}]})
    # Reproduce the first handler red's lost-SLA projection, retaining the
    # frozen input, original sample sizes and all consistent report fields.
    document = captured()
    document["plan_sha256"] = plan.fingerprint
    document["raw_metrics"]["raw_data"]["ai_stream_load_v1"].update(
        workload_id=str(plan.workload_id), plan_sha256=plan.fingerprint)
    job, raw, owner = original_job(document)
    job.input_payload = {"ai_stream_load_plan": plan.model_dump(mode="json")}
    assert job.output_payload["run_intent"] == "probe"
    with pytest.raises(ValueError, match="AI stream history source is invalid"):
        project(job, raw, owner)


@pytest.mark.parametrize("damage", ["bool", "nan", "negative", "empty", "version", "unknown"])
def test_malformed_or_unversioned_sla_is_rejected_before_execution(damage):
    sla = criteria()
    if damage == "bool": sla["max_error_rate"] = True
    elif damage == "nan": sla["max_ttft_p95_ms"] = float("nan")
    elif damage == "negative": sla["min_completed_output_tokens_per_second"] = -1
    elif damage == "empty": sla.pop("max_error_rate")
    elif damage == "version": sla["schema_version"] = 2
    else: sla["private_unrecognized_criterion"] = 1
    with pytest.raises(ValueError):
        frozen(sla=sla)
