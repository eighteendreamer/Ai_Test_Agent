"""Approved sustained 1→2→4 load, original windows and independent metric reader."""
import asyncio
import json
from threading import Lock
import time
from uuid import uuid4

import pytest

from src.application.observability import metrics
from src.application.performance.ai_stream_load import AIStreamLoadPlan
from src.application.performance.ai_stream_history import prepare_ai_stream_history
from src.schemas.tool_job import ToolJobStatus
from src.schemas.framework_tool_projection import TOOL_PROJECTION_VERSION_KEY, TOOL_PROJECTION_KEY
from tests.model_stream_metrics_assertions import ACTIVE, TOKENS, OBSERVATIONS, stream_metric
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import evidence_scope, freeze, live
from tests.test_ai_stream_load_tool import tool_scope, prepare, decide, resume, load_artifact
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import governed
from tests.test_metrics_multiprocess import Worker


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("profile,window,duration,expected", [
    ("cold-gap", 2, 3, "inconclusive"), ("sustained", 4, 6, "pass")])
async def test_approved_sustained_stages_windows_and_process_metrics_keep_the_same_original_samples(
        harness, tmp_path, monkeypatch, transport, profile, window, duration, expected):
    lock, current, peak = Lock(), 0, 0
    received = 0

    def write(handler, raw):
        nonlocal current, peak, received
        with lock:
            current += 1
            peak = max(peak, current)
            received += 1
            number = received
        try:
            # The captured first completion at 2131ms left a real empty 2s
            # window. This explicit negative profile preserves that gap under
            # warm interpreters too; the separate longer plan is a new workload.
            time.sleep(2.2 if profile == "cold-gap" and number == 1 else .2)
            handler.wfile.write(raw)
        finally:
            with lock:
                current -= 1

    directory = tmp_path / "shared-metrics"
    monkeypatch.setenv("QA_METRICS_MULTIPROCESS_DIR", str(directory.resolve()))
    registry = metrics.Registry(multiprocess_directory=str(directory))
    monkeypatch.setattr(metrics, "REGISTRY", registry)
    scraper = Worker(directory)
    measurements, stop = [], asyncio.Event()

    async def observe():
        while not stop.is_set():
            text = await asyncio.to_thread(scraper.request)
            measurements.append({"at": time.perf_counter(),
                "active": stream_metric(ACTIVE, transport=transport, text=text),
                "completed_output_tokens": stream_metric(TOKENS, source="dto", transport=transport, text=text)})
            try:
                await asyncio.wait_for(stop.wait(), timeout=.2)
            except TimeoutError:
                pass  # Scheduled sampling interval; this does not retry model work.

    try:
        await asyncio.to_thread(scraper.request)
        with _provider(transport, write_body=write) as (url, sends):
            async with governed(harness, _config(transport, url), max_calls=180,
                    max_tokens=8_000_000) as h, evidence_scope(h), tool_scope(h):
                data = freeze(h, stages=((1, 1), (2, 60), (4, 100))).model_dump(mode="json")
                for stage in data["stages"][1:]:
                    stage["duration_seconds"] = duration
                frozen = AIStreamLoadPlan.model_validate({**data, "sla": {"schema_version": 1,
                    "min_samples_per_stage": 1, "window_seconds": window, "min_samples_per_window": 1,
                    "max_error_rate": 0}})
                # The historical short-load helper defaults to a v2.0 graph
                # without original tool projection material. Use the current
                # projection contract before preparing this new larger input;
                # official filesystem offload may replace the model preview.
                h.state["context_bundle"][TOOL_PROJECTION_VERSION_KEY] = 3
                await prepare(h, frozen)
                assert sends == []
                await decide(h)
                observing = asyncio.create_task(observe())
                began = time.perf_counter()
                try:
                    completed = await resume(h)
                except BaseException:
                    failed = await h.jobs.get_job(h.proposal.job.id)
                    (tmp_path / "failed-tool-result.json").write_text(json.dumps({
                        "status": failed.status.value, "output": failed.output_payload,
                        "projection_version": h.state["context_bundle"].get(TOOL_PROJECTION_VERSION_KEY),
                        "provider_requests": len(sends)}, indent=2), encoding="utf-8")
                    raise
                finally:
                    elapsed = time.perf_counter() - began
                    stop.set()
                    await observing
                job = await h.jobs.get_job(h.proposal.job.id)
                # Preserve this exact production result before any oracle can
                # fail and the owned fixture removes its DB/object resources.
                (tmp_path / "settled-tool-result.json").write_text(json.dumps({
                    "status": job.status.value, "output": job.output_payload,
                    "provider_requests": len(sends)}, indent=2), encoding="utf-8")
                original = (await h.policy._evidence._objects.read_object_uri(load_artifact(job.output_payload)["path"]))["content"]
                (tmp_path / "original-load.json").write_bytes(original)
                assert job.status == ToolJobStatus.completed and job.output_payload["verdict"] == expected
                assert job.output_payload["sla_result"]["passed"] is (True if expected == "pass" else None)
                if profile == "cold-gap":
                    assert "ai_stream.stages.0.windows.0.measured_complete_count" in job.output_payload["sla_result"]["missing_metrics"]
                from src.application.deep_agents.framework_transcript import deserialize_messages
                messages = deserialize_messages(completed.state["framework_messages"])
                assert [m.type for m in messages] == ["human", "ai", "tool", "ai"]
                assert TOOL_PROJECTION_KEY in messages[2].artifact
                material = messages[2].artifact[TOOL_PROJECTION_KEY]
                assert json.loads(material["model_content"])["status"] == "completed"
                load = job.output_payload["metrics"]["ai_stream_load"]
                assert load["schema_version"] == 4
                assert peak == 4 and current == 0
                assert [stage["concurrency"] for stage in load["stages"]] == [1, 2, 4]
                for stage in load["stages"][1:]:
                    assert stage["termination_reason"] == "duration_elapsed"
                    assert stage["observation_window_ms"] >= duration * 1000
                    assert stage["attempted_requests"] > stage["concurrency"]
                    assert len(stage["windows"]) >= 2
                    assert sum(w["ai_stream"]["sample_count"] for w in stage["windows"]) == stage["attempted_requests"]
                original = (await h.policy._evidence._objects.read_object_uri(load_artifact(job.output_payload)["path"]))["content"]
                history = prepare_ai_stream_history(job, original, project_id=str(uuid4()))
                assert history["metrics"] == job.output_payload["metrics"] and history["verdict"] == expected
                ledger = await h.calls.snapshot(h.binding)
                assert len(sends) == ledger.reserved_calls == load["attempted_sample_count"]
                assert ledger.actual_tokens == len(sends) * 10 and all(c.phase == "completed" for c in ledger.calls)
                assert not [t for t in asyncio.all_tasks() if t.get_name().startswith("ai-stream-load:")]
                await asyncio.to_thread(registry.render)  # Publish final original producer state.
                text = await asyncio.to_thread(scraper.request)
                labels = {"source": "dto", "transport": transport}
                assert stream_metric(TOKENS, **labels, text=text) == len(sends) * 3
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured", text=text) == len(sends)
                assert stream_metric(ACTIVE, transport=transport, text=text) == 0
                assert any(row["active"] > 0 for row in measurements)
                assert all(0 <= row["active"] <= 4 for row in measurements)
                assert [r["completed_output_tokens"] for r in measurements] == sorted(r["completed_output_tokens"] for r in measurements)
                await resume(h)
                await asyncio.to_thread(registry.render)
                replay = await asyncio.to_thread(scraper.request)
                assert stream_metric(TOKENS, **labels, text=replay) == len(sends) * 3
                assert await h.calls.snapshot(h.binding) == ledger
                (tmp_path / "original-load.json").write_bytes(original)
                (tmp_path / "model-metrics.txt").write_text(text, encoding="utf-8")
                (tmp_path / "capacity-observations.json").write_text(json.dumps({"transport": transport,
                    "samples": measurements, "provider_peak": peak, "settled_requests": len(sends),
                    "completed_output_tokens": len(sends) * 3, "observed_seconds": elapsed,
                    "offloaded_preview": messages[2].content != material["model_content"],
                    "original_model_content_chars": len(material["model_content"]),
                    "completed_output_tokens_per_second": len(sends) * 3 / elapsed,
                    "profile": profile, "stage_duration_seconds": duration, "window_seconds": window,
                    "verdict": expected,
                    "scope": "approved local SDK/stores and explicit frozen profile; not supplier long stability or maximum capacity"}, indent=2), encoding="utf-8")
    finally:
        stop.set()
        await asyncio.to_thread(scraper.close)
        registry._publisher.close()
