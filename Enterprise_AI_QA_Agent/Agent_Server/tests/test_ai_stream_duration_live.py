"""Real SDK/PG/Redis/RustFS with controlled loopback duration loads."""
import asyncio
from dataclasses import asdict
import json
from threading import Event, Lock
import time
from uuid import uuid4

import pytest

from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
from src.application.performance.ai_stream_history import prepare_ai_stream_history
from src.application.performance.perf_runner_service import PerfRunnerService
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from src.runtime.execution_context import framework_owner_scope
from src.schemas.tool_job import ToolJobStatus
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import freeze, evidence_scope, live
from tests.test_ai_stream_load_tool import tool_scope, prepare, decide, resume, load_artifact
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import governed
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live as formal_live


def plan(h, *, duration=1, requests=30):
    return AIStreamLoadPlan.model_validate({**freeze(h).model_dump(mode="json"),
        "stages": [{"concurrency": 1, "requests": 1},
            {"concurrency": 2, "requests": requests, "duration_seconds": duration}],
        "sla": {"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0}})


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_original_sdk_sustains_frozen_stage_and_measures_its_complete_window(harness, tmp_path, transport):
    lock, current, peak = Lock(), 0, 0
    def write(handler, raw):
        nonlocal current, peak
        with lock:
            current += 1
            peak = max(current, peak)
        try:
            time.sleep(.1)
            handler.wfile.write(raw)
        finally:
            with lock: current -= 1
    with _provider(transport, write_body=write) as (url, sends):
        async with governed(harness, _config(transport, url), max_calls=40, max_tokens=2_000_000) as h, evidence_scope(h) as evidence:
            frozen = plan(h)
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            with framework_owner_scope(h.owner.runtime_owner):
                result = await runner.execute_ai_stream_load(frozen)
            parsed = PerfResultParser().parse(result.raw_metrics)
            report = PerfReportBuilder().build_ai_stream_load(parsed, run_id="duration-sdk")
            load = parsed.metrics.ai_stream_load
            assert result.status == "completed" and report.verdict == "pass"
            assert load["schema_version"] == 3 and load["stage_plan"] == [s.model_dump(mode="json") for s in frozen.stages]
            stage = load["stages"][1]
            assert stage["termination_reason"] == "duration_elapsed" and stage["observation_window_ms"] >= 1000
            assert 2 < stage["attempted_requests"] < 30 and peak == 2 and current == 0
            assert stage["ai_stream"]["completed_output_tokens_per_second"] == pytest.approx(
                stage["attempted_requests"] * 3000 / stage["observation_window_ms"])
            ledger = await h.calls.snapshot(h.binding)
            assert ledger.reserved_calls == len(sends) == load["attempted_sample_count"]
            assert ledger.actual_tokens == len(sends) * 10 and all(call.phase == "completed" for call in ledger.calls)
            originals = []
            for call in ledger.calls:
                observation = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                originals.append(await evidence.read_response(h.binding, call.intent, observation.response))
            assert len(originals) == len(sends) and not [t for t in asyncio.all_tasks() if t.get_name().startswith("ai-stream-load:")]
            (tmp_path / "duration-original.json").write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["duration_elapsed", "request_limit_reached"])
async def test_duration_crosses_original_approval_job_report_history_and_terminal_replay(harness, tmp_path, outcome):
    def write(handler, raw):
        time.sleep(.1)
        handler.wfile.write(raw)
    with _provider("openai_chat_completions", write_body=write) as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url), max_calls=40,
                max_tokens=2_000_000) as h, evidence_scope(h), tool_scope(h):
            frozen = plan(h, duration=1 if outcome == "duration_elapsed" else 60,
                requests=30 if outcome == "duration_elapsed" else 2)
            await prepare(h, frozen)
            assert sends == []
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            expected = "pass" if outcome == "duration_elapsed" else "inconclusive"
            assert job.status == (ToolJobStatus.completed if expected == "pass" else ToolJobStatus.partial)
            assert job.output_payload["verdict"] == expected
            assert job.output_payload["metrics"]["ai_stream_load"]["stages"][1]["termination_reason"] == outcome
            artifact = load_artifact(job.output_payload)
            raw = (await h.policy._evidence._objects.read_object_uri(artifact["path"]))["content"]
            projected = prepare_ai_stream_history(job, raw, project_id=str(uuid4()))
            assert projected["verdict"] == expected
            before = await h.calls.snapshot(h.binding)
            await resume(h)
            assert await h.calls.snapshot(h.binding) == before
            assert len(sends) == before.reserved_calls
            (tmp_path / "duration-tool-original.json").write_bytes(raw)


@formal_live
@pytest.mark.asyncio
@pytest.mark.parametrize("duration,verdict", [(.001, "pass"), (60, "inconclusive")])
async def test_formal_duration_uses_original_assessment_and_duplicate_ack(formal_harness, tmp_path, duration, verdict):
    from tests.test_ai_stream_controlled_case import (
        test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
    )
    await run_formal(formal_harness, tmp_path, "openai_chat_completions", "approved",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0},
        expected_report_verdict=verdict, stage_duration_seconds=duration, sla_receipt_mode="omitted")


@live
@pytest.mark.asyncio
async def test_cancelled_duration_drains_original_parallel_sdk_attempts(harness):
    entered, release, lock = Event(), Event(), Lock()
    received = 0
    def write(handler, raw):
        nonlocal received
        with lock:
            received += 1
            number = received
            if number == 3: entered.set()
        handler.wfile.flush()
        if number > 1 and not release.wait(12):
            return
        try:
            handler.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass  # Only the two original test consumers were explicitly cancelled.
    with _provider("openai_chat_completions", write_body=write) as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h):
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            with framework_owner_scope(h.owner.runtime_owner):
                execution = asyncio.create_task(runner.execute_ai_stream_load(plan(h, duration=60)))
                try:
                    assert await asyncio.to_thread(entered.wait, 10)
                    execution.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await execution
                finally:
                    release.set()
                    if not execution.done(): execution.cancel()
                    await asyncio.gather(execution, return_exceptions=True)
            ledger = await h.calls.snapshot(h.binding)
            assert len(sends) == ledger.reserved_calls == 3 and ledger.unknown_calls == 2
            assert ledger.actual_tokens == 10
            assert all(call.outcome_code == "request_cancelled" for call in ledger.calls if call.phase == "unknown")
            assert not [task for task in asyncio.all_tasks() if task.get_name().startswith("ai-stream-load:")]
            assert runner._semaphore._value == h.settings.orchestration.performance_max_concurrent_runs
