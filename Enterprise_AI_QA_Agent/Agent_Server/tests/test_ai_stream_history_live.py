"""Original approved SDK result -> project-owned PG history, no fake engine."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.performance_testing_mode.plan_state import PerfMetrics, PerfRun
from src.schemas.project import ProjectCreateRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_framework_chat_models import TRANSPORTS


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_original_sdk_job_indexes_once_and_rebuilt_reader_keeps_source_and_project(formal_harness, tmp_path, transport, monkeypatch, caplog):
    async def check(p):
        settings = p.h.settings.model_copy(deep=True)
        settings.database.postgres_perf_runs_table = "ai_hist_" + uuid4().hex
        store = PerfMetricsStore(settings)
        project = p.formal.project.id
        original_job = deepcopy(p.job)
        try:
            assert await store.initialize()
            from src.application.performance import perf_metrics_store as implementation
            connect = implementation.postgres_connect
            caplog.set_level("INFO", logger=implementation.__name__)
            @contextmanager
            def rolled_back(settings):
                with connect(settings) as conn:
                    yield conn
                    raise ConnectionError("Controlled SDK history transaction rollback")
            with monkeypatch.context() as patch:
                patch.setattr(implementation, "postgres_connect", rolled_back)
                assert not await store.save_ai_stream_report(p.job.id, measurement=p.measurement, project_id=project)
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT count(*) AS n FROM {store._table}")
                assert cur.fetchone()["n"] == 0
            assert not any(row.getMessage() == "performance_ai_history_saved" for row in caplog.records)
            original_save = store._save_ai_stream_report_sync
            def lost_commit_reply(*args, **kwargs):
                assert original_save(*args, **kwargs) is True
                raise ConnectionError("Controlled SDK history commit acknowledgement loss")
            with monkeypatch.context() as patch:
                patch.setattr(store, "_save_ai_stream_report_sync", lost_commit_reply)
                assert not await store.save_ai_stream_report(p.job.id, measurement=p.measurement, project_id=project)
            # A fresh store and concurrent duplicate consumers use the same
            # immutable source; they cannot generate a new observation/load.
            restored = PerfMetricsStore(settings)
            assert await restored.initialize()
            assert await asyncio.gather(*(restored.save_ai_stream_report(p.job.id,
                measurement=p.measurement, project_id=project) for _ in range(2))) == [True, True]
            history = await restored.list_ai_stream_reports(project_id=project, plan_sha256=p.plan.fingerprint)
            assert len(history) == 1
            record, = history
            assert record["run_id"] == p.job.id and record["plan_id"] == p.plan.fingerprint
            assert record["engine"] == "python_sdk" and record["backend"] == "python"
            assert record["target_url"] is None and record["source_kind"] == "ai_stream_sdk"
            assert record["source"]["workload_id"] == str(p.plan.workload_id)
            assert record["source"]["tool_job_id"] == p.job.id
            assert record["source"]["case_source"]["case_version_id"] == p.formal.version.id != p.formal.newer.id
            assert record["metrics"] == p.job.output_payload["metrics"]
            assert record["verdict"] == "baseline" and record["status"] == "completed"
            assert record["metrics"]["throughput_tps"] is None and record["metrics"]["p95_ms"] is None
            # SDK records never masquerade as an HTTP baseline/listing.
            assert await restored.list_runs(project_id=project) == []
            assert await restored.get_baseline("", project_id=project) is None
            other = await p.formal.env.projects.create(ProjectCreateRequest(project_key="ai-history-other", name="SDK history other"))
            assert await restored.list_ai_stream_reports(project_id=other.id) == []
            assert not await restored.save_ai_stream_report(p.job.id, measurement=p.measurement, project_id=other.id)
            # Original HTTP baseline/history in the same table retain their
            # own identity and are never returned as SDK measurements.
            http_run = PerfRun(run_id="http-" + uuid4().hex, plan_id="http-plan", status="completed")
            http_metrics = PerfMetrics(samples=87, p95_ms=6)
            assert await restored.save_run(http_run, http_metrics, "pass", "http://owned", project_id=project)
            assert (await restored.get_baseline("http://owned", project_id=project)) == http_metrics
            assert [row["run_id"] for row in await restored.list_runs(project_id=project)] == [http_run.run_id]
            assert [row["run_id"] for row in await restored.list_ai_stream_reports(project_id=project)] == [p.job.id]
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT to_jsonb(t) AS row FROM {store._table} t WHERE run_id=%s", (p.job.id,))
                before = cur.fetchone()["row"]
            assert not await restored.save_ai_stream_report(p.job.id, measurement=p.measurement,
                project_id=str(uuid4()))
            assert not await restored.save_ai_stream_report(p.job.id, measurement=p.measurement,
                project_id="free-text-project")
            assert not await restored.save_ai_stream_report(p.job.id, measurement=p.measurement + b" ", project_id=project)
            assert await restored.list_ai_stream_reports(project_id=str(uuid4())) == []
            assert await restored.list_ai_stream_reports(project_id=project, plan_sha256="f" * 64) == []
            # The old HTTP writer cannot adopt a colliding SDK history ID.
            assert not await restored.save_run(PerfRun(run_id=p.job.id, plan_id=p.plan.fingerprint,
                status="completed"), PerfMetrics(samples=999), "fail", "http://owned", project_id=project)
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT to_jsonb(t) AS row FROM {store._table} t WHERE run_id=%s", (p.job.id,))
                assert cur.fetchone()["row"] == before
            assert await p.h.jobs.get_job(p.job.id) == original_job
            assert await p.s.calls.snapshot(p.s.binding) == p.ledger
            assert len(p.sends) == 5
            (tmp_path / "sdk-history.json").write_text(json.dumps(history, default=str, indent=2), encoding="utf-8")
        finally:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {store._table}")
    await run_formal(formal_harness, tmp_path, transport, "approved", after_approved=check)
