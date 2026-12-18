from __future__ import annotations

import json
import xml.etree.ElementTree as ET
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.application.performance.engine_adapter import RunOptions
from src.application.performance.jmeter_engine_adapter import JMeterEngineAdapter
from src.modes.performance_testing_mode.plan_state import (
    DataParam,
    PerfLimits,
    PerfPlan,
    PerfTarget,
    PerfWorkloadConfig,
    RampStage,
    SLAConfig,
    Correlation,
)
from src.modes.performance_testing_mode.contracts import PHASE_PLAN_RESOLVED, STATE_METADATA_KEY
from src.modes.performance_testing_mode.runtime import PerformanceTestingModeRuntime
from src.application.performance.request_validation import request_validation
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from src.modes.performance_testing_mode.plan_state import PerfRun
from dataclasses import asdict


def test_jmeter_build_script_contains_core_jmx_elements():
    plan = PerfPlan(
        plan_id="plan-1",
        title="Load <Plan>",
        engine="jmeter",
        targets=[
            PerfTarget(
                name="primary",
                url="http://localhost:8080/api/v1/users?q=1",
                method="GET",
                headers={"Authorization": "Bearer token"},
            )
        ],
        workload=PerfWorkloadConfig(
            model="open",
            mode="constant_arrival_rate",
            target_rate_rps=20,
            virtual_users=40,
            hold_seconds=90,
        ),
        data_params=[DataParam(name="users", ref="users.csv")],
        sla=SLAConfig(p95_ms=500, error_rate=0.01),
    )

    artifact = JMeterEngineAdapter().build_script(plan)

    assert artifact.engine == "jmeter"
    assert artifact.filename == "test.jmx"
    assert "<ThreadGroup" in artifact.script_content
    assert "<HTTPSamplerProxy" in artifact.script_content
    assert "host.docker.internal" in artifact.script_content
    assert "HTTP Header Manager" in artifact.script_content
    assert "CSVDataSet" in artifact.script_content
    assert "ConstantThroughputTimer" in artifact.script_content
    assert "<stringProp name=\"throughput\">72000</stringProp>" in artifact.script_content
    assert artifact.data_files == {"data/users.csv": "users.csv"}


def test_jmeter_builds_bounded_closed_ramp_stages_and_preserves_ordered_journey():
    plan = PerfPlan(
        engine="jmeter",
        targets=[PerfTarget(name="login", url="http://localhost/login"),
            PerfTarget(name="profile", url="http://localhost/profile")],
        correlations=[Correlation(extract="ticket", from_path="session.credential",
            into_header="Authorization")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=4,
            hold_seconds=6, ramp_stages=[RampStage(target=1, duration="333ms"),
                RampStage(target=4, duration="5.667s")]),
    )

    script = JMeterEngineAdapter().build_script(plan).script_content
    root = ET.fromstring(script)
    group = root.find(".//ThreadGroup")

    assert group is not None
    assert group.findtext("stringProp[@name='ThreadGroup.num_threads']") == "${__P(qa_perf.smoke_vus,4)}"
    assert group.findtext("stringProp[@name='ThreadGroup.ramp_time']") == "0"
    assert group.findtext("stringProp[@name='ThreadGroup.scheduler']") == "${__P(qa_perf.scheduler,true)}"
    assert group.findtext("stringProp[@name='ThreadGroup.duration']") == "${__P(qa_perf.duration,6)}"
    assert len(root.findall(".//IfController")) == 3  # Active load, inactive wait, ordered-request dependency.
    groovy_conditions = [node.findtext("stringProp[@name='IfController.condition']", "")[11:-2]
        for node in root.findall(".//IfController")]
    assert all(condition and "," not in condition
        for condition in groovy_conditions)
    ramp_condition = groovy_conditions[0]
    assert "threadNumber < activeUsers" in ramp_condition
    assert "Math.ceil(activeUsers)" not in ramp_condition
    assert len(root.findall(".//HTTPSamplerProxy")) == 2
    assert script.index('testname="login"') < script.index('testname="profile"')
    assert "5.667" not in script  # the parsed JMX uses the millisecond stage clock, not rounded seconds.
    assert "333L" in script and "5667L" in script
    assert "qa_perf.closed_ramp_start_nanos" in script
    assert "JMeterContextService.getTestStartTime()" not in script
    assert "${qa_corr_0}" in script and "JMESPathCache" in script
    assert len(root.findall(".//TestAction[@testclass='TestAction']")) == 1
    assert "OpenModelThreadGroup" not in script
    command = JMeterEngineAdapter().run_command(JMeterEngineAdapter().build_script(plan), RunOptions())
    assert "-Jsample_variables=qa_iteration,qa_extract_0,qa_dependency_0,qa_type_0,qa_header_0,qa_stage_index" in command.command


def test_jmeter_ramp_records_journey_admission_stage_in_every_sample():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="login", url="http://127.0.0.1/login"),
        PerfTarget(name="profile", url="http://127.0.0.1/profile")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=2,
            hold_seconds=3, ramp_stages=[RampStage(target=1, duration="1s"),
                RampStage(target=2, duration="2s")]))
    adapter = JMeterEngineAdapter()
    script = adapter.build_script(plan)
    command = adapter.run_command(script, RunOptions())

    condition = ET.fromstring(script.script_content).findtext(
        ".//IfController/stringProp[@name='IfController.condition']", "")
    assert "vars.putAll(['qa_stage_index'" in condition
    assert script.sample_variables == ["qa_stage_index"]
    assert "-Jsample_variables=qa_stage_index" in command.command


def test_jmeter_closed_ramp_uses_monotonic_clock_for_stage_boundaries():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://127.0.0.1/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=1,
            hold_seconds=2, ramp_stages=[RampStage(target=1, duration="1s"),
                RampStage(target=1, duration="1s")]))

    script = JMeterEngineAdapter().build_script(plan).script_content

    assert "qa_perf.closed_ramp_start_nanos" in script
    assert script.count("System.nanoTime()") >= 2
    assert "System.currentTimeMillis()" not in script


@pytest.mark.parametrize(("model", "mode"), [
    ("open", "ramping_arrival_rate"),
    ("open", "constant_arrival_rate"),
])
def test_jmeter_still_rejects_unbounded_open_stages(model, mode):
    plan = PerfPlan(engine="jmeter", workload=PerfWorkloadConfig(
        model=model, mode=mode, virtual_users=4,
        ramp_stages=[RampStage(target=2, duration="2s"), RampStage(target=4, duration="3s")]))

    with pytest.raises(ValueError, match="JMeter staged workload ramp_stages require a bounded closed ramping_vus plan"):
        JMeterEngineAdapter().build_script(plan)


def test_jmeter_rejects_open_ramping_arrival_rate_without_explicit_stages():
    plan = PerfPlan(engine="jmeter", workload=PerfWorkloadConfig(
        model="open", mode="ramping_arrival_rate", target_rate_rps=5, hold_seconds=6))

    with pytest.raises(ValueError, match="JMeter staged workload ramp_stages require a bounded closed ramping_vus plan"):
        JMeterEngineAdapter().build_script(plan)


def test_jmeter_builds_default_stages_for_ramping_vus_without_explicit_stages():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=3, hold_seconds=3))

    script = JMeterEngineAdapter().build_script(plan).script_content

    assert "<stringProp name=\"ThreadGroup.num_threads\">${__P(qa_perf.smoke_vus,3)}</stringProp>" in script
    assert "1000L" in script and "2000L" in script


@pytest.mark.parametrize(("duration", "hold_seconds"), [("2s) pause(10h)", 2), ("0.1ms", 1)])
def test_jmeter_rejects_unsafe_or_unrepresentable_ramp_duration(duration, hold_seconds):
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus",
        virtual_users=2, hold_seconds=hold_seconds, ramp_stages=[RampStage(target=1, duration=duration)]))

    with pytest.raises(ValueError, match="JMeter ramp stage duration"):
        JMeterEngineAdapter().build_script(plan)


def test_jmeter_rejects_ramp_duration_sum_that_differs_from_hold_window():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=2,
            hold_seconds=6, ramp_stages=[RampStage(target=1, duration="2s"),
                RampStage(target=2, duration="3s")]))

    with pytest.raises(ValueError, match="JMeter ramp stage durations must exactly match workload hold_seconds"):
        JMeterEngineAdapter().build_script(plan)


def test_jmeter_rejects_ramp_stage_above_plan_virtual_user_limit():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        limits=PerfLimits(max_vus=3),
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=3,
            hold_seconds=5, ramp_stages=[RampStage(target=2, duration="2s"),
                RampStage(target=4, duration="3s")]))

    with pytest.raises(ValueError, match="JMeter ramp virtual users 4 exceed the plan limit 3"):
        JMeterEngineAdapter().build_script(plan)


def test_jmeter_smoke_script_uses_fixed_iterations_without_the_load_ramp():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus",
        virtual_users=4, hold_seconds=5, ramp_stages=[RampStage(target=2, duration="2s"),
            RampStage(target=4, duration="3s")]))
    adapter = JMeterEngineAdapter()

    script = adapter.build_smoke_script(plan).script_content

    assert script.count("<ThreadGroup ") == 1
    assert "ramping_vus" not in script
    assert "qa_stage_active" not in script
    command = adapter.run_command(adapter.build_smoke_script(plan), adapter.build_smoke_options(plan))
    assert "-Jqa_perf.scheduler=false" in command.command
    assert "-Jqa_perf.smoke_iterations=3" in command.command


def test_jmeter_smoke_for_implicit_ramping_vus_does_not_expand_default_load_stages():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://localhost/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=4, hold_seconds=5))

    script = JMeterEngineAdapter().build_smoke_script(plan).script_content

    assert "<IfController" not in script
    assert "qa_perf.smoke_iterations" in script


@pytest.mark.asyncio
async def test_performance_runtime_returns_jmeter_stage_rejection_before_running_engine():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://127.0.0.1:8000/owned")],
        workload=PerfWorkloadConfig(model="open", mode="ramping_arrival_rate", virtual_users=4,
            ramp_stages=[RampStage(target=2, duration="2s"), RampStage(target=4, duration="3s")]))
    state = {
        "session_id": "session-stage-rejection",
        "phase": PHASE_PLAN_RESOLVED,
        "plan": plan.model_dump(mode="json"),
    }
    context = SimpleNamespace(session_id="session-stage-rejection", trace_id="trace-stage-rejection",
        turn_id="turn-stage-rejection", context_bundle={STATE_METADATA_KEY: state})

    result = await PerformanceTestingModeRuntime().handle({}, context)

    assert result["status"] == "error"
    assert result["phase"] == "failed"
    assert "JMeter staged workload ramp_stages require a bounded closed ramping_vus plan" in result["summary"]
    assert "JMeter staged workload ramp_stages require a bounded closed ramping_vus plan" in result["errors"]
    assert "script_built" not in result["performance_testing_state"]["phase_history"]


def test_jmeter_run_command_uses_non_gui_report_generation():
    adapter = JMeterEngineAdapter(image="custom/jmeter:latest")
    artifact = adapter.build_script(PerfPlan(engine="jmeter", targets=[], workload=PerfWorkloadConfig(
        model="closed", mode="constant_vus", virtual_users=1, hold_seconds=1)))

    cmd = adapter.run_command(artifact, RunOptions(is_smoke=True, environment={"foo": "bar"}))

    assert cmd.image == "custom/jmeter:latest"
    assert cmd.command[:4] == ["jmeter", "-n", "-t", "/work/test.jmx"]
    assert "-e" in cmd.command
    assert "/work/report" in cmd.command
    assert "-Jqa_perf.smoke=true" in cmd.command
    assert "-Jfoo=bar" in cmd.command


def test_jmeter_parse_statistics_json_maps_total_metrics():
    stats = {
        "Total": {
            "sampleCount": 33224,
            "errorCount": 2,
            "errorPct": 0.5,
            "meanResTime": 376.5,
            "medianResTime": 6.0,
            "minResTime": 0.0,
            "maxResTime": 8231.0,
            "pct1ResTime": 435.0,
            "pct2ResTime": 491.95,
            "pct3ResTime": 7830.0,
            "throughput": 262.59,
        },
        "Login": {"sampleCount": 10},
    }

    metrics = JMeterEngineAdapter().parse_results(json.dumps(stats))

    assert metrics.samples == 33224
    assert metrics.error_count == 2
    assert metrics.error_rate == 0.005
    assert metrics.throughput_tps == 262.59
    assert metrics.avg_ms == 376.5
    assert metrics.p50_ms == 6.0
    assert metrics.p90_ms == 435.0
    assert metrics.p95_ms == 491.95
    assert metrics.p99_ms == 7830.0
    assert metrics.raw_data["Login"]["sampleCount"] == 10


def test_jmeter_closed_ramp_metrics_are_projected_by_admission_stage_into_report_stages():
    plan = PerfPlan(engine="jmeter", run_intent="regression",
        targets=[PerfTarget(name="owned", url="http://127.0.0.1:8080/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=2,
            hold_seconds=6, ramp_stages=[RampStage(target=2, duration="2s"),
                RampStage(target=4, duration="4s")]))
    jtl = "timeStamp,elapsed,label,responseCode,success,threadName,qa_stage_index\n"
    jtl += "1000500,10,owned,200,true,Thread-1,0\n"
    jtl += "1001900,30,owned,500,false,Thread-1,0\n"
    jtl += "1002000,5,owned,200,true,Thread-2,1\n"
    jtl += "1008000,8,owned,200,true,Thread-3,1\n"
    stats = {"Total": {"sampleCount": 4, "errorCount": 1, "errorPct": 25,
        "meanResTime": 13.25, "medianResTime": 9, "minResTime": 5, "maxResTime": 30,
        "pct1ResTime": 28, "pct2ResTime": 29, "pct3ResTime": 29, "throughput": 0.66},
        "__jtl": jtl}

    raw = JMeterEngineAdapter().parse_results(json.dumps(stats), plan=plan)
    parsed = PerfResultParser().parse(raw)
    report = PerfReportBuilder().build(parsed, plan, PerfRun(status="completed", exit_code=0))

    stages = raw.raw_data["stages"]
    assert [(stage["samples"], stage["throughput_tps"], stage["error_rate"]) for stage in stages] == [
        (2, 1.0, 0.5), (2, 0.5, 0.0),
    ]
    assert (stages[0]["target"], stages[0]["p50_ms"], stages[0]["p95_ms"], stages[0]["p99_ms"]) == (
        2, 10.0, 30.0, 30.0,
    )
    assert stages[0]["status_codes"] == {"200": 1, "500": 1}
    assert raw.raw_data["stage_percentile_method"] == "nearest_rank"
    assert raw.raw_data["stage_throughput_window"] == "planned_interval"
    assert report.request_validation["status"] == "failed"
    assert "qa_status_0" in report.request_validation["failed_checks"]
    assert parsed.metrics.stages[0].samples == 2
    assert [point.rate_or_vus for point in parsed.curve] == [2.0, 4.0]
    assert "## 逐级负载阶段" in report.report_markdown
    assert "| 1 | 0→2 |" in report.report_markdown
    assert "| 10.0 ms | 30.0 ms | 30.0 ms |" in report.report_markdown
    assert "逐级负载阶段" in report.report_html
    output = PerfReportBuilder().output(report, project_id="project-stage-test")
    assert output["metrics"]["stages"][0]["samples"] == 2
    assert json.loads(output["artifacts"][2]["content"])["metrics"]["stages"][0]["p99_ms"] == 30.0


def test_jmeter_closed_ramp_metrics_reject_missing_or_unknown_admission_stage():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="owned", url="http://127.0.0.1/owned")],
        workload=PerfWorkloadConfig(model="closed", mode="ramping_vus", virtual_users=1,
            hold_seconds=2, ramp_stages=[RampStage(target=1, duration="2s")]))
    total = {"Total": {"sampleCount": 1, "errorPct": 0}}

    with pytest.raises(ValueError, match="JMeter ramp metrics require JTL stage identity"):
        JMeterEngineAdapter().parse_results(json.dumps(total), plan=plan)

    total["__jtl"] = "timeStamp,elapsed,label,responseCode,success,qa_stage_index\n1001,1,owned,200,true,1\n"
    with pytest.raises(ValueError, match="JMeter ramp JTL has stage index outside the frozen plan"):
        JMeterEngineAdapter().parse_results(json.dumps(total), plan=plan)


def test_ordered_journey_keeps_credentials_out_of_sample_variables():
    plan = PerfPlan(engine="jmeter", targets=[PerfTarget(name="login", url="http://localhost/login"),
        PerfTarget(name="profile", url="http://localhost/profile")],
        correlations=[Correlation(extract="ticket", from_path="session.credential", into_header="Authorization")],
        workload=PerfWorkloadConfig(model="closed", mode="constant_vus", virtual_users=1, hold_seconds=1))
    adapter = JMeterEngineAdapter()
    script = adapter.build_script(plan)
    assert script.script_content.count("<ThreadGroup ") == 1
    assert script.script_content.index('testname="login"') < script.script_content.index('testname="profile"')
    assert "${qa_corr_0}" in script.script_content and "JMESPathCache" in script.script_content
    cmd = adapter.run_command(script, RunOptions(is_smoke=True, smoke_iterations=3, smoke_vus=1))
    assert "-Jsample_variables=qa_iteration,qa_extract_0,qa_dependency_0,qa_type_0,qa_header_0" in cmd.command
    assert "-Jqa_perf.scheduler=false" in cmd.command
    assert "-Jqa_perf.smoke_vus=1" in cmd.command


@pytest.mark.parametrize("variant,verdict", [("normal", "pass"), ("wrong-status", "fail"),
    ("negative", "pass"), ("chain", "pass")])
def test_actual_jmeter_statuses_and_boolean_evidence_drive_report(variant, verdict):
    directory = Path(__file__).parent / "fixtures/legacy_performance_contracts/p5-jmeter-response-final"
    plan = PerfPlan.model_validate_json((directory / f"{variant}-plan.json").read_text(encoding="utf-8"))
    plan.run_intent = "regression"
    plan.sla = SLAConfig(p99_ms=10000, error_rate=0.01)
    summary = (directory / f"{variant}-summary.json").read_text(encoding="utf-8")
    raw = JMeterEngineAdapter().parse_results(summary)
    validation = request_validation(json.loads(summary), plan)
    assert validation["status"] == ("failed" if verdict == "fail" else "passed")
    report = PerfReportBuilder().build(PerfResultParser().parse(raw), plan,
        PerfRun(status="completed", exit_code=0, raw_metrics=asdict(raw), evidence={"status": "saved"}))
    assert report.verdict == verdict
    if variant == "chain":
        assert validation["correlations"][0]["extraction"]["passes"] == 3
        assert validation["correlations"][0]["binding"]["passes"] == 3
        assert "qa_corr_0" not in json.loads(summary)["__jtl"].splitlines()[0]


@pytest.mark.parametrize("damage", ["absent", "empty", "truncated", "duplicated"])
@pytest.mark.parametrize("entry", ["smoke", "probe", "regression"])
def test_incomplete_jtl_cannot_qualify_a_successful_dashboard(tmp_path, damage, entry):
    from src.application.performance.perf_runner_service import ExecutionResult, PerfRunnerService
    from test_performance_runner import _Settings

    directory = Path(__file__).parent / "fixtures/legacy_performance_contracts/p5-jmeter-response-final"
    plan = PerfPlan.model_validate_json((directory / "normal-plan.json").read_bytes())
    stats = json.loads((directory / "normal-summary.json").read_bytes())
    lines = stats.pop("__jtl").splitlines(keepends=True)
    assert len(lines) == 4 and stats["Total"]["sampleCount"] == 3
    (tmp_path / "report").mkdir()
    (tmp_path / "report/statistics.json").write_text(json.dumps(stats), encoding="utf-8")
    if damage != "absent":
        rows = {"empty": [], "truncated": lines[:-1], "duplicated": lines + lines[-1:]}[damage]
        (tmp_path / "result.jtl").write_text("".join(rows), encoding="utf-8")
    summary = PerfRunnerService._read_summary_artifact(tmp_path, tmp_path / "summary.json")
    if entry == "smoke":
        smoke = PerfRunnerService(_Settings())._validate_smoke(ExecutionResult(0, "", "", summary_json=summary), plan)
        assert not smoke.passed
        validation = smoke.request_validation
    else:
        plan.run_intent = entry
        plan.sla = SLAConfig(p99_ms=10000, error_rate=0.01)
        raw = JMeterEngineAdapter().parse_results(summary, plan=plan)
        report = PerfReportBuilder().build(PerfResultParser().parse(raw), plan,
            PerfRun(status="completed", exit_code=0, raw_metrics=asdict(raw), evidence={"status": "saved"}))
        assert report.sla_result.passed is True
        assert report.verdict == "inconclusive"
        validation = report.request_validation
    assert validation["status"] == "missing"
    assert validation["missing_checks"] == [
        "jmeter_jtl" if damage in {"absent", "empty"} else "jmeter_jtl_sample_count"]
