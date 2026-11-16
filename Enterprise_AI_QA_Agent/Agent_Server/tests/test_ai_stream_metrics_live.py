"""Actual SDK stream -> original response -> domain report -> isolated PG."""
from dataclasses import asdict
import json
import os
from time import perf_counter
from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.performance.engine_adapter import RawMetrics
from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.performance_testing_mode.contracts import PHASE_ANALYZED, PHASE_RESULT_COLLECTED, STATE_METADATA_KEY
from src.modes.performance_testing_mode.plan_state import PerformanceTestingState, PerfMetrics, PerfPlan, PerfRun
from src.modes.performance_testing_mode.runtime import PerformanceTestingModeRuntime
from src.runtime.execution_context import framework_owner_scope
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_dto import dto_request
from tests.test_framework_model_policy import governed
from tests.test_framework_stream_performance import delayed_body


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="actual PG/Redis/RustFS required")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_actual_native_measurement_roundtrips_domain_report_without_another_load(harness, tmp_path, transport):
    with _provider(transport, write_body=delayed_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"): h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            h.models.set_framework_model_call_policy(h.policy)
            h.settings.database.postgres_perf_runs_table = "ai_stream_perf_" + uuid4().hex
            metrics_store = PerfMetricsStore(h.settings)
            assert await metrics_store.initialize()
            deltas = []
            async def receive(value): deltas.append(value)
            try:
                started = perf_counter()
                with framework_owner_scope(h.owner.runtime_owner):
                    async with h.models.stream_handler(receive):
                        result = await h.models.invoke(h.request.model_key, dto_request(h))
                window_ms = (perf_counter() - started) * 1000
                before = await h.calls.snapshot(h.binding)
                call, = before.calls
                selected = next(row for row in call.response_observations if row.observation_id == call.settled_response_id)
                original = await evidence.read_response(h.binding, call.intent, selected.response)
                performance = original["data"]["response_summary"]["stream_performance_v1"]
                assert performance == result.response_summary["stream_performance_v1"]
                raw = RawMetrics(samples=1, raw_data={"ai_stream_observations_v1": {"schema_version": 1,
                    "observation_window_ms": window_ms, "samples": [{"sample_id": f"{h.binding.binding_id}:{call.intent.attempt_id}",
                        "outcome": "complete", "performance": performance}]}})
                plan = PerfPlan(plan_id="ai-report-" + uuid4().hex)
                run = PerfRun(run_id="ai-report-" + uuid4().hex, plan_id=plan.plan_id, status="completed",
                    raw_metrics=asdict(raw))
                state = PerformanceTestingState(session_id=h.session_id, phase=PHASE_RESULT_COLLECTED, plan=plan, run=run)
                context = SimpleNamespace(context_bundle={STATE_METADATA_KEY: state.model_dump()},
                    session_id=h.session_id, turn_id=h.binding.turn_id, trace_id="ai-domain-report")
                runtime = PerformanceTestingModeRuntime()  # No engine/runner is available to replay.
                runtime._metrics_store = metrics_store
                report = await runtime.handle({}, context)
                assert report["status"] == "completed" and report["metrics_persistence"]["status"] == "saved"
                summary = report["metrics"]["ai_stream"]
                assert summary["status"] == "complete" and summary["sample_count"] == 1
                assert summary["ttft_ms"]["p95"] == performance["ttft_ms"]
                assert summary["completed_output_tokens_per_second"] == pytest.approx(3000 / window_ms)
                assert summary["completed_output_tokens"] == 3
                assert "AI 流式观测" in report["report_markdown"] and "AI 流式观测" in report["report_html"]
                artifact = next(row for row in report["artifacts"] if row["type"] == "performance_metrics_json")
                assert json.loads(artifact["content"])["metrics"]["ai_stream"] == summary
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT metrics_json FROM {metrics_store._table} WHERE run_id=%s", (run.run_id,))
                    stored = PerfMetrics.model_validate(cur.fetchone()["metrics_json"])
                assert stored.ai_stream == summary
                await h.provider.close()
                # An analyzed report can retry only its original write. A fresh
                # runtime has no model or load runner to call as a fallback.
                context.context_bundle[STATE_METADATA_KEY]["phase"] = PHASE_ANALYZED
                restarted = PerformanceTestingModeRuntime()
                restarted._metrics_store = PerfMetricsStore(h.settings)
                restored = await restarted.handle({}, context)
                assert restored["metrics"]["ai_stream"] == summary
                assert restored["report_markdown"] == report["report_markdown"]
                assert restored["report_html"] == report["report_html"]
                assert len(sends) == 1 and len(deltas) == performance["text_delta_count"]
                assert await h.calls.snapshot(h.binding) == before
                for name, value in (("original-model-response", original), ("reported-metrics", report["metrics"]),
                        ("report-only-restoration", restored["metrics"])):
                    (tmp_path / (name + ".json")).write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
                (tmp_path / "actual-report.md").write_text(report["report_markdown"], encoding="utf-8")
                (tmp_path / "actual-report.html").write_text(report["report_html"], encoding="utf-8")
            finally:
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"DROP TABLE {metrics_store._table}")
                for upload in await h.calls.evidence_uploads(h.binding): await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()
