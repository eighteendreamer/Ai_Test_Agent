"""Finite duration stages preserve bounded dispatch and original measurement semantics."""
import asyncio
from time import perf_counter

import pytest

from src.application.performance.ai_stream_load import AIStreamLoadStage
from tests.test_ai_stream_metrics import sample
from tests.test_ai_stream_sla import criteria, frozen, measurement
from tests.test_ai_stream_stage_report import parse
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder


def test_duration_enters_the_frozen_plan_without_changing_legacy_stage_wire():
    old = AIStreamLoadStage(concurrency=1, requests=4)
    assert old.model_dump(mode="json") == {"concurrency": 1, "requests": 4}
    stage = AIStreamLoadStage(concurrency=1, requests=4, duration_seconds=.2)
    plan = frozen().model_copy(update={"stages": (stage,)})
    assert stage.model_dump(mode="json")["duration_seconds"] == .2
    assert plan.fingerprint != plan.model_copy(update={"stages": (old,)}).fingerprint


@pytest.mark.parametrize("value", [0, -1, True, float("nan"), float("inf"), "1"])
def test_duration_requires_a_positive_finite_number(value):
    with pytest.raises(ValueError):
        AIStreamLoadStage(concurrency=1, requests=2, duration_seconds=value)


@pytest.mark.asyncio
async def test_duration_refills_a_free_slot_without_waiting_for_the_slowest_request():
    from src.application.performance.ai_stream_stage import execute_ai_stream_stage
    refill, active, peak = asyncio.Event(), set(), 0
    started = []
    async def invoke(index):
        nonlocal peak
        active.add(index)
        peak = max(peak, len(active))
        started.append(index)
        if index == 0:
            await asyncio.wait_for(refill.wait(), .5)
        else:
            if index == 2: refill.set()
            await asyncio.sleep(.025)
        active.remove(index)
        return sample(str(index), 1, 2, 3)
    stage = AIStreamLoadStage(concurrency=2, requests=40, duration_seconds=.12)
    began = perf_counter()
    values, measured = await execute_ai_stream_stage(stage, invoke, task_prefix="ai-stream-load:duration-unit")
    assert measured["status"] == "completed" and measured["termination_reason"] == "duration_elapsed"
    assert measured["observation_window_ms"] >= 120 and perf_counter() - began < 1
    assert refill.is_set() and 2 < len(values) < 40 and peak == 2 and not active
    assert [value["sample_id"] for value in values] == [str(index) for index in range(len(values))]
    assert measured["ai_stream"]["completed_output_tokens_per_second"] == pytest.approx(
        len(values) * 3000 / measured["observation_window_ms"])
    assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("ai-stream-load:duration-unit")]


@pytest.mark.asyncio
async def test_request_cap_before_duration_is_stopped_without_idle_padding():
    from src.application.performance.ai_stream_stage import execute_ai_stream_stage
    async def invoke(index):
        await asyncio.sleep(.005)
        return sample(str(index), 1, 2, 3)
    values, measured = await execute_ai_stream_stage(
        AIStreamLoadStage(concurrency=1, requests=2, duration_seconds=1), invoke, task_prefix="ai-stream-load:cap")
    assert len(values) == 2 and measured["status"] == "stopped"
    assert measured["termination_reason"] == "request_limit_reached" and measured["observation_window_ms"] < 500


@pytest.mark.asyncio
async def test_a_wait_wakeup_without_completion_does_not_exhaust_a_full_inflight_stage(monkeypatch):
    from src.application.performance.ai_stream_stage import execute_ai_stream_stage
    original_wait, calls = asyncio.wait, 0
    async def wake_early(tasks, **kwargs):
        nonlocal calls
        calls += 1
        if calls == 1:
            return set(), set(tasks)
        return await original_wait(tasks, **kwargs)
    monkeypatch.setattr(asyncio, "wait", wake_early)
    async def invoke(index):
        await asyncio.sleep(.06)
        return sample(str(index), 1, 2, 3)
    values, measured = await execute_ai_stream_stage(AIStreamLoadStage(concurrency=2, requests=2, duration_seconds=.04),
        invoke, task_prefix="ai-stream-load:duration-early-wakeup")
    assert len(values) == 2 and measured["status"] == "completed"
    assert measured["termination_reason"] == "duration_elapsed"


@pytest.mark.asyncio
async def test_duration_cancellation_drains_all_started_slots():
    from src.application.performance.ai_stream_stage import execute_ai_stream_stage
    entered, active = asyncio.Event(), set()
    async def invoke(index):
        active.add(index)
        if len(active) == 2: entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            active.remove(index)
    task = asyncio.create_task(execute_ai_stream_stage(AIStreamLoadStage(concurrency=2, requests=100, duration_seconds=10),
        invoke, task_prefix="ai-stream-load:duration-cancel"))
    await asyncio.wait_for(entered.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not active and not [t for t in asyncio.all_tasks() if t.get_name().startswith("ai-stream-load:duration-cancel")]


@pytest.mark.asyncio
async def test_unknown_sample_stops_refill_and_keeps_a_finished_sibling():
    from src.application.performance.ai_stream_stage import execute_ai_stream_stage
    async def invoke(index):
        if index == 0:
            return {"sample_id": "unknown", "outcome": "unknown", "performance": None}
        await asyncio.sleep(.02)
        return sample(str(index), 1, 2, 3)
    values, measured = await execute_ai_stream_stage(AIStreamLoadStage(concurrency=2, requests=100, duration_seconds=10),
        invoke, task_prefix="ai-stream-load:duration-unknown")
    assert len(values) == 2 and measured["status"] == "stopped"
    assert measured["termination_reason"] == "sample_unconfirmed"
    assert measured["ai_stream"]["unknown_count"] == measured["ai_stream"]["measured_complete_count"] == 1


@pytest.mark.asyncio
async def test_deadline_before_first_dispatch_is_a_missing_measurement_not_a_completed_stage(monkeypatch):
    from src.application.performance import ai_stream_stage as module
    clock = iter([0, .002, .003])
    monkeypatch.setattr(module, "perf_counter", lambda: next(clock))
    async def forbidden(_index):
        pytest.fail("An already elapsed duration dispatched a new request")
    values, measured = await module.execute_ai_stream_stage(
        AIStreamLoadStage(concurrency=1, requests=2, duration_seconds=.001), forbidden,
        task_prefix="ai-stream-load:duration-empty")
    assert values == [] and measured["status"] == "stopped"
    assert measured["termination_reason"] == "sample_unconfirmed" and measured["ai_stream"]["status"] == "empty"


def duration_document():
    document = measurement(criteria())
    load = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
    load.update(schema_version=3, planned_sample_count=11, stage_plan=[
        {"concurrency": 1, "requests": 1}, {"concurrency": 2, "requests": 10, "duration_seconds": .001}])
    load["stages"][1].update(planned_requests=10, duration_seconds=.001, termination_reason="duration_elapsed")
    return document


def test_duration_completion_keeps_unused_cap_distinct_from_unfinished_work():
    document = duration_document()
    report = PerfReportBuilder().build_ai_stream_load(parse(document), run_id="original-duration")
    assert report.verdict == "pass" and report.sla_result.passed is True
    assert report.metrics.ai_stream_load["unattempted_sample_count"] == 8
    for content in (report.report_markdown, report.report_html):
        assert "持续时间" in content and "请求上限" in content


def test_a_duration_without_reviewed_sla_remains_an_explicit_probe():
    document = duration_document()
    document["raw_metrics"]["raw_data"]["ai_stream_load_v1"].pop("sla")
    report = PerfReportBuilder().build_ai_stream_load(parse(document), run_id="duration-probe")
    assert report.run_intent == "probe" and report.verdict == "baseline"


def test_the_builder_still_refuses_unattempted_work_in_a_finite_stage_projection():
    parsed = parse(measurement(criteria()))
    # Explicit corrupt projection variant of the preserved Worker sample.
    # A duration exception must not weaken the pre-existing finite-load guard.
    parsed.metrics.ai_stream_load["unattempted_sample_count"] = 1
    report = PerfReportBuilder().build_ai_stream_load(parsed, run_id="finite-missing-work")
    assert report.verdict == "inconclusive" and report.sla_result.passed is None


@pytest.mark.parametrize("damage", ["short_window", "stage_plan", "version", "false_reason", "missing_stage"])
def test_duration_measurement_cannot_upgrade_a_short_or_mismatched_original(damage):
    document = duration_document()
    load = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
    if damage == "short_window": load["stages"][1]["duration_seconds"] = 1_000_000
    elif damage == "stage_plan": load["stage_plan"][1]["concurrency"] = 3
    elif damage == "version": load["schema_version"] = 2
    elif damage == "false_reason": load["stages"][1]["termination_reason"] = "request_limit_reached"
    else: load["stage_plan"].append({"concurrency": 3, "requests": 3})
    with pytest.raises(ValueError, match="AI stream load measurement is invalid"):
        parse(document)


def test_inline_history_cannot_discard_the_frozen_duration_and_keep_a_finite_report():
    from tests.test_ai_stream_history import original_job, project
    from tests.test_ai_stream_stage_report import captured
    plan = frozen().model_copy(update={"stages": (AIStreamLoadStage(concurrency=1, requests=1),
        AIStreamLoadStage(concurrency=2, requests=2, duration_seconds=1000))})
    document = captured()
    document["plan_sha256"] = plan.fingerprint
    document["raw_metrics"]["raw_data"]["ai_stream_load_v1"].update(
        workload_id=str(plan.workload_id), plan_sha256=plan.fingerprint)
    job, raw, owner = original_job(document)
    job.input_payload = {"ai_stream_load_plan": plan.model_dump(mode="json")}
    with pytest.raises(ValueError, match="AI stream history source is invalid"):
        project(job, raw, owner)
