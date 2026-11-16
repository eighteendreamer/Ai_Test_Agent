"""Bounded domain loads use the original governed SDK calls and evidence."""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict
import json
import logging
import os
import threading
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
from src.application.performance.perf_runner_service import PerfRunnerService
from src.runtime.execution_context import framework_owner_scope
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _model_runtime, _provider, _reply
from tests.test_framework_model_dto import dto_request
from tests.test_framework_model_policy import governed


def freeze(h, stages=((1, 1), (2, 2))):
    from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage

    return AIStreamLoadPlan.freeze(model_runtime=h.models, model_key=h.request.model_key,
        request=dto_request(h), stages=tuple(AIStreamLoadStage(concurrency=c, requests=n) for c, n in stages))


@asynccontextmanager
async def evidence_scope(h):
    if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"):
        h.settings.storage.rustfs_endpoint = endpoint
    objects = ArtifactStorageService(h.settings)
    h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
    h.models.set_framework_model_call_policy(h.policy)
    try:
        yield evidence
    finally:
        for upload in await h.calls.evidence_uploads(h.binding):
            await objects.delete_object_uri(upload.target.storage_uri)
        await objects.close()


live = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="actual PG/Redis/RustFS required")


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_staged_load_uses_three_original_requests_and_actual_concurrency(harness, tmp_path, transport):
    gate = threading.Barrier(2, timeout=12)
    arrivals = []
    def write_body(handler, raw):
        handler.wfile.flush()
        arrivals.append(len(arrivals))
        if len(arrivals) > 1:
            gate.wait()
        handler.wfile.write(raw)

    with _provider(transport, write_body=write_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h) as evidence:
            plan = freeze(h)
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            outer_deltas = []
            async def receive(delta): outer_deltas.append(delta)
            with framework_owner_scope(h.owner.runtime_owner):
                async with h.models.stream_handler(receive):
                    result = await runner.execute_ai_stream_load(plan)
            assert result.status == "completed"
            batch = result.raw_metrics.raw_data["ai_stream_observations_v1"]
            summary = summarize_ai_stream_batch(batch)
            assert summary["status"] == "complete"
            assert summary["sample_count"] == summary["measured_complete_count"] == len(sends) == 3
            assert summary["completed_output_tokens"] == 9 and summary["error_rate"] == 0
            assert summary["completed_output_tokens_per_second"] == pytest.approx(9000 / batch["observation_window_ms"])
            assert outer_deltas == [] and not gate.broken and len(arrivals) == 3
            metadata = result.raw_metrics.raw_data["ai_stream_load_v1"]
            assert metadata["plan_sha256"] == plan.fingerprint
            assert metadata["planned_sample_count"] == metadata["attempted_sample_count"] == 3
            assert [stage["concurrency"] for stage in metadata["stages"]] == [1, 2]
            assert [stage["status"] for stage in metadata["stages"]] == ["completed", "completed"]
            assert all(stage["observation_window_ms"] > 0 for stage in metadata["stages"])
            assert [stage["ai_stream"]["sample_count"] for stage in metadata["stages"]] == [1, 2]
            assert [stage["ai_stream"]["ttft_ms"]["count"] for stage in metadata["stages"]] == [1, 2]
            assert all(stage["ai_stream"]["completed_output_tokens_per_second"] > 0 for stage in metadata["stages"])
            from src.modes.performance_testing_mode.result_parser import PerfResultParser
            parsed = PerfResultParser().parse(result.raw_metrics)
            assert parsed.metrics.ai_stream == summary and parsed.metrics.throughput_tps is None
            snapshot = await h.calls.snapshot(h.binding)
            assert snapshot.reserved_calls == 3 and snapshot.actual_tokens == 30
            assert len({call.intent.logical_call_id for call in snapshot.calls}) == 3
            assert all(call.phase == "completed" for call in snapshot.calls)
            originals = []
            for call in snapshot.calls:
                selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                original = await evidence.read_response(h.binding, call.intent, selected.response)
                originals.append(original)
                assert original["data"]["response_summary"]["stream_performance_v1"] in [
                    sample["performance"] for sample in batch["samples"]]
            # Same frozen workload cannot create fresh measurements or resend.
            with framework_owner_scope(h.owner.runtime_owner):
                repeated = await runner.execute_ai_stream_load(plan)
            assert repeated.status == "stopped" and len(sends) == 3
            assert await h.calls.snapshot(h.binding) == snapshot
            assert summarize_ai_stream_batch(repeated.raw_metrics.raw_data["ai_stream_observations_v1"])["status"] == "partial"
            (tmp_path / "load-result.json").write_text(json.dumps(asdict(result), indent=2), encoding="utf-8")
            (tmp_path / "original-responses.json").write_text(json.dumps(originals, indent=2), encoding="utf-8")


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["model", "runtime"])
async def test_frozen_drift_stops_before_http_and_has_no_measured_success(harness, change):
    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h):
            plan = freeze(h)
            if change == "model":
                h.registry.current = h.registry.current.model_copy(update={"temperature": .9})
            else:
                h.settings.model.llm_request_timeout_seconds += 1
            with framework_owner_scope(h.owner.runtime_owner):
                result = await PerfRunnerService(h.settings, model_runtime_service=h.models).execute_ai_stream_load(plan)
            assert result.status == "stopped" and sends == []
            assert (await h.calls.snapshot(h.binding)).reserved_calls == 0
            summary = summarize_ai_stream_batch(result.raw_metrics.raw_data["ai_stream_observations_v1"])
            assert summary["unknown_count"] == 1 and summary["completed_output_tokens"] is None
            assert len(result.raw_metrics.raw_data["ai_stream_load_v1"]["stages"]) == 1


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_failed_smoke_never_enters_higher_stage_or_retries(harness, transport):
    with _provider(transport, status=503) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h):
            with framework_owner_scope(h.owner.runtime_owner):
                result = await PerfRunnerService(h.settings, model_runtime_service=h.models).execute_ai_stream_load(freeze(h))
            snapshot = await h.calls.snapshot(h.binding)
            assert result.status == "stopped" and len(sends) == snapshot.unknown_calls == 1
            assert snapshot.charged_tokens == snapshot.calls[0].intent.reserved_tokens
            batch = result.raw_metrics.raw_data["ai_stream_observations_v1"]
            assert len(batch["samples"]) == 1 and batch["samples"][0]["outcome"] == "failed"
            assert summarize_ai_stream_batch(batch)["error_rate"] == 1


@live
@pytest.mark.asyncio
async def test_cancellation_drains_inflight_sdk_and_preserves_unknown_attempt(harness):
    from tests.test_model_sdk_fault_http import fault_gateway

    with fault_gateway("openai_chat_completions", "cancel") as (url, sends, replies, errors):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h):
            plan = freeze(h)
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            async def wait_until_response_started():
                while not replies:
                    await asyncio.sleep(.01)
            with framework_owner_scope(h.owner.runtime_owner):
                task = asyncio.create_task(runner.execute_ai_stream_load(plan))
                try:
                    await asyncio.wait_for(wait_until_response_started(), 10)
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            snapshot = await h.calls.snapshot(h.binding)
            assert len(sends) == snapshot.reserved_calls == snapshot.unknown_calls == 1
            assert snapshot.calls[0].outcome_code == "request_cancelled" and not errors
            assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("ai-stream-load:")]
            # The original slot is released after every SDK task has settled.
            assert runner._semaphore._value == h.settings.orchestration.performance_max_concurrent_runs


@live
@pytest.mark.asyncio
async def test_unbound_load_is_rejected_instead_of_bypassing_root_policy(harness):
    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h):
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            with pytest.raises(RuntimeError, match="owner"):
                await runner.execute_ai_stream_load(freeze(h))
            assert sends == [] and (await h.calls.snapshot(h.binding)).reserved_calls == 0


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["truncated", "missing_usage", "budget"])
async def test_second_stage_stops_remaining_waves_and_preserves_all_started_outcomes(harness, fault):
    transport = "openai_chat_completions"
    received = 0
    def reply(_body):
        nonlocal received
        received += 1
        response = _reply(transport)
        if received > 1 and fault == "truncated":
            response["choices"][0]["finish_reason"] = "length"
        if received > 1 and fault == "missing_usage":
            response.pop("usage")
        return response
    with _provider(transport, response_factory=reply) as (url, sends):
        async with governed(harness, _config(transport, url),
                max_calls=2 if fault == "budget" else 8) as h, evidence_scope(h):
            with framework_owner_scope(h.owner.runtime_owner):
                result = await PerfRunnerService(h.settings, model_runtime_service=h.models).execute_ai_stream_load(
                    freeze(h, ((1, 1), (2, 4), (3, 3))))
            assert result.status == "stopped" and len(sends) == (2 if fault == "budget" else 3)
            metadata = result.raw_metrics.raw_data["ai_stream_load_v1"]
            assert metadata["planned_sample_count"] == 8 and metadata["attempted_sample_count"] == 3
            assert [stage["status"] for stage in metadata["stages"]] == ["completed", "stopped"]
            summary = summarize_ai_stream_batch(result.raw_metrics.raw_data["ai_stream_observations_v1"])
            assert summary["status"] == "partial"
            if fault == "truncated":
                assert summary["incomplete_count"] == 2 and summary["complete_count"] == 1
            elif fault == "missing_usage":
                assert summary["complete_count"] == 3 and summary["measured_complete_count"] == 1
                assert summary["exclusion_reasons"]["output_usage_unavailable"] == 2
            else:
                assert summary["unknown_count"] == 1 and summary["complete_count"] == 2
                snapshot = await h.calls.snapshot(h.binding)
                assert snapshot.reserved_calls == 2 and snapshot.actual_tokens == 20


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_cancelling_parallel_stage_drains_both_original_requests(harness, transport):
    entered, release = threading.Event(), threading.Event()
    lock = threading.Lock()
    received = 0
    def write_body(handler, raw):
        nonlocal received
        with lock:
            received += 1
            sequence = received
            if sequence == 3: entered.set()
        handler.wfile.flush()
        if sequence > 1:
            if not release.wait(12):
                return
        try:
            handler.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass  # The two real consumers have been cancelled.
    with _provider(transport, write_body=write_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h):
            runner = PerfRunnerService(h.settings, model_runtime_service=h.models)
            with framework_owner_scope(h.owner.runtime_owner):
                task = asyncio.create_task(runner.execute_ai_stream_load(freeze(h, ((1, 1), (2, 2), (3, 3)))))
                try:
                    assert await asyncio.to_thread(entered.wait, 10), "Both second-stage HTTP requests must arrive"
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await task
                finally:
                    release.set()
                    if not task.done(): task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
            snapshot = await h.calls.snapshot(h.binding)
            assert len(sends) == snapshot.reserved_calls == 3 and snapshot.unknown_calls == 2
            assert snapshot.actual_tokens == 10
            assert sorted(call.phase for call in snapshot.calls) == ["completed", "unknown", "unknown"]
            assert all(call.outcome_code == "request_cancelled" for call in snapshot.calls if call.phase == "unknown")
            assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("ai-stream-load:")]
            assert runner._semaphore._value == h.settings.orchestration.performance_max_concurrent_runs


def test_frozen_plan_detaches_original_request_and_serializes_without_credentials():
    from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
    from src.schemas.model_config import ModelInvocationRequest
    from pydantic import ValidationError

    config = _config("openai_chat_completions", "http://127.0.0.1:1/v1")
    models = _model_runtime(config)
    request = ModelInvocationRequest(system_prompt="fixture", messages=[{"role": "user", "content": "original"}])
    plan = AIStreamLoadPlan.freeze(model_runtime=models, model_key=config.key, request=request,
        stages=(AIStreamLoadStage(concurrency=1, requests=1),))
    before = plan.model_dump_json()
    request.messages[0]["content"] = "mutated"
    assert json.loads(plan.request_json)["messages"][0]["content"] == "original"
    assert plan.model_dump_json() == before
    assert config.api_key not in before and "extra_headers_hash" in before
    assert AIStreamLoadPlan.model_validate_json(before).fingerprint == plan.fingerprint
    with pytest.raises(ValidationError):
        plan.parameters.capabilities.streaming = False


@pytest.mark.asyncio
async def test_actual_formatter_retains_failed_load_position_without_payload(caplog):
    from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
    from src.core.config import get_settings
    from src.core.log_format import ContextFormatter
    from src.schemas.model_config import ModelInvocationRequest

    config = _config("openai_chat_completions", "http://127.0.0.1:1/v1")
    models = _model_runtime(config)  # No policy: reject before authentication or HTTP.
    plan = AIStreamLoadPlan.freeze(model_runtime=models, model_key=config.key,
        request=ModelInvocationRequest(system_prompt="PRIVATE_LOAD_PROMPT", messages=[]),
        stages=(AIStreamLoadStage(concurrency=1, requests=1),))
    owner = SimpleNamespace(binding=SimpleNamespace(binding_id="load-logging-unit"))
    caplog.set_level(logging.INFO)
    with framework_owner_scope(owner):
        result = await PerfRunnerService(get_settings(), model_runtime_service=models).execute_ai_stream_load(plan)
    assert result.status == "stopped"
    records = [record for record in caplog.records if record.name.endswith("perf_runner_service")]
    rendered = "\n".join(ContextFormatter("%(message)s").format(record) for record in records)
    assert f"ai-stream:{plan.workload_id}:0:0" in rendered
    assert "PRIVATE_LOAD_PROMPT" not in rendered and config.api_key not in rendered


@pytest.mark.parametrize("stages", [[], [(2, 2)], [(1, 1), (1, 2)], [(1, 1), (3, 2)], [(True, 1)], [(1, 0)]])
def test_invalid_or_nonprogressive_stages_are_rejected(stages):
    from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
    from src.schemas.model_config import ModelInvocationParameters, ModelInvocationRequest, ModelTransportOptions

    config = _config("openai_chat_completions", "http://127.0.0.1:1/v1")
    with pytest.raises(ValueError):
        AIStreamLoadPlan(workload_id=uuid4(), parameters=ModelInvocationParameters.from_configuration(config),
            runtime_parameters_json="{}", request_json=ModelInvocationRequest(system_prompt="fixture", messages=[]).model_dump_json(),
            transport_options=ModelTransportOptions(timeout_seconds=1, max_retries=0),
            stages=tuple(AIStreamLoadStage(concurrency=c, requests=n) for c, n in stages))
