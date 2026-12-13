"""Original SDK/approval stores produce and consume settlement-window evidence."""
import json
import time
from uuid import uuid4

import pytest

from src.application.performance.ai_stream_load import AIStreamLoadPlan
from src.application.performance.ai_stream_history import prepare_ai_stream_history
from src.schemas.tool_job import ToolJobStatus
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import freeze, evidence_scope, live
from tests.test_ai_stream_load_tool import tool_scope, prepare, decide, resume, load_artifact
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply
from tests.test_framework_model_policy import governed
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live as formal_live


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_original_sdk_windows_preserve_every_sample_timing_and_history(harness, tmp_path, transport, sustained=False):
    def write(handler, raw):
        time.sleep(.03)
        handler.wfile.write(raw)
    with _provider(transport, write_body=write) as (url, sends):
        async with governed(harness, _config(transport, url), max_calls=40, max_tokens=2_000_000) as h, evidence_scope(h), tool_scope(h):
            frozen = freeze(h).model_dump(mode="json")
            if sustained:
                frozen["stages"][1].update(requests=30, duration_seconds=1)
            plan = AIStreamLoadPlan.model_validate({**frozen, "sla": {
                "schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
                "window_seconds": 60, "min_samples_per_window": 1}})
            await prepare(h, plan)
            assert sends == []
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            assert job.status == ToolJobStatus.completed and job.output_payload["verdict"] == "pass"
            load = job.output_payload["metrics"]["ai_stream_load"]
            assert load["schema_version"] == 4 and load["stage_plan"] == [s.model_dump(mode="json") for s in plan.stages]
            for stage in load["stages"]:
                timings = stage["sample_timings"]
                assert len(timings) == stage["attempted_requests"]
                assert all(0 <= row["started_ms"] <= row["completed_ms"] <= stage["observation_window_ms"] for row in timings)
                assert sum(w["ai_stream"]["sample_count"] for w in stage["windows"]) == len(timings)
                window, = stage["windows"]
                assert window["ai_stream"]["completed_output_tokens"] == stage["ai_stream"]["completed_output_tokens"]
                assert window["ai_stream"]["token_throughput_scope"] == "completed_measured_requests_by_settlement_window"
            artifact = load_artifact(job.output_payload)
            raw = (await h.policy._evidence._objects.read_object_uri(artifact["path"]))["content"]
            history = prepare_ai_stream_history(job, raw, project_id=str(uuid4()))
            assert history["verdict"] == "pass" and history["metrics"] == job.output_payload["metrics"]
            ledger = await h.calls.snapshot(h.binding)
            await resume(h)
            assert await h.calls.snapshot(h.binding) == ledger and ledger.reserved_calls == len(sends) == load["attempted_sample_count"]
            assert len(sends) > 3 if sustained else len(sends) == 3
            if sustained:
                assert load["stages"][1]["termination_reason"] == "duration_elapsed"
                assert load["stages"][1]["observation_window_ms"] >= 1000
            (tmp_path / "window-original.json").write_bytes(raw)


@live
@pytest.mark.asyncio
async def test_approved_mixed_text_load_preserves_token_counts_and_ttft_shortfall(harness, tmp_path):
    transport = "openai_chat_completions"
    def reply(_body):
        response = _reply(transport)
        if len(sends) == 2:  # Only the serial stage contains a text-free completion.
            response["choices"][0]["message"]["content"] = ""
        return response

    with _provider(transport, response_factory=reply) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h), tool_scope(h, runtime_port=True):
            frozen = freeze(h, stages=((1, 2), (2, 2))).model_dump(mode="json")
            plan = AIStreamLoadPlan.model_validate({**frozen, "sla": {
                "schema_version": 1, "min_samples_per_stage": 2, "max_ttft_p95_ms": 60_000,
                "max_ttft_p99_ms": 60_000, "window_seconds": 60, "min_samples_per_window": 2}})
            await prepare(h, plan)
            assert sends == []
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            output = job.output_payload
            assert job.status == ToolJobStatus.completed and output["verdict"] == "inconclusive"
            assert output["sla_result"]["missing_metrics"] == [
                "ai_stream.stages.0.ttft_ms.count", "ai_stream.stages.0.windows.0.ttft_ms.count"]
            stages = output["metrics"]["ai_stream_load"]["stages"]
            assert len(stages) == 2
            for stage, expected in zip(stages, (1, 2)):
                window, = stage["windows"]
                for summary in (stage["ai_stream"], window["ai_stream"]):
                    assert summary["measured_complete_count"] == summary["response_total_ms"]["count"] == 2
                    assert summary["ttft_ms"]["count"] == expected and summary["completed_output_tokens"] == 6
            artifact = load_artifact(output)
            raw = (await h.policy._evidence._objects.read_object_uri(artifact["path"]))["content"]
            history = prepare_ai_stream_history(job, raw, project_id=str(uuid4()))
            assert history["verdict"] == "inconclusive" and history["metrics"] == output["metrics"]
            ledger = await h.calls.snapshot(h.binding)
            await resume(h)
            assert await h.calls.snapshot(h.binding) == ledger and ledger.reserved_calls == len(sends) == 4
            (tmp_path / "mixed-window-original.json").write_bytes(raw)


@live
@pytest.mark.asyncio
async def test_sustained_stage_keeps_original_window_measurements_after_approval(harness, tmp_path):
    await test_original_sdk_windows_preserve_every_sample_timing_and_history(
        harness, tmp_path, "openai_chat_completions", sustained=True)


@formal_live
@pytest.mark.asyncio
@pytest.mark.parametrize("minimum,expected", [(1, "pass"), (3, "inconclusive")])
async def test_original_formal_assessment_uses_frozen_window_sample_floor(formal_harness, tmp_path, minimum, expected):
    from tests.test_ai_stream_controlled_case import (
        test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
    )
    await run_formal(formal_harness, tmp_path, "openai_chat_completions", "approved", frozen_sla={
        "schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
        "window_seconds": 60, "min_samples_per_window": minimum},
        expected_report_verdict=expected, sla_receipt_mode="omitted")
