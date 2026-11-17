"""Real approved SDK result -> original object -> explicit report-only index."""
import asyncio
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.report_service import ReportService
from src.infrastructure.postgres_runtime import postgres_connect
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
async def test_rebuilt_report_consumer_retries_index_without_replaying_sdk(formal_harness, tmp_path, transport, monkeypatch):
    async def check(p):
        settings = p.h.settings.model_copy(deep=True)
        settings.database.postgres_perf_runs_table = "ai_index_" + uuid4().hex
        store = PerfMetricsStore(settings)
        objects = p.h.policy._evidence._objects
        original = deepcopy(p.job)
        artifact = next(row for row in original.output_payload["artifacts"] if row["type"] == "ai_stream_load_json")
        session_id, project = original.session_id, p.formal.project.id
        def service():
            return ReportService(store=p.h.store, tool_job_service=p.h.jobs,
                perf_metrics_store=PerfMetricsStore(settings), artifact_storage_service=objects)
        try:
            assert await store.initialize()
            # This call has only persisted Session/Job/object/index ports.
            indexer = service()
            raw = (await objects.read_object_uri(artifact["path"]))["content"]
            assert raw == p.measurement
            with monkeypatch.context() as patch:
                async def unavailable(*args, **kwargs):
                    raise ConnectionError("Controlled original object read outage")
                patch.setattr(objects, "read_object_uri", unavailable)
                failed = await indexer.index_ai_stream_history(session_id, original.id)
                assert failed.status == "failed" and failed.retryable
            assert await store.list_ai_stream_reports(project_id=project) == []
            # Same-size object drift is rejected against the original SHA;
            # no repair, source rewrite or workload replay is attempted.
            with monkeypatch.context() as patch:
                read = objects.read_object_uri
                async def corrupted(uri):
                    value = await read(uri)
                    return {**value, "content": b"X" + value["content"][1:]}
                patch.setattr(objects, "read_object_uri", corrupted)
                damaged = await service().index_ai_stream_history(session_id, original.id)
                assert damaged.status == "failed" and damaged.retryable
            assert await store.list_ai_stream_reports(project_id=project) == []
            # The real transaction commits, but its return is lost. Rebuild
            # the consumer and confirm the original row, never the workload.
            with monkeypatch.context() as patch:
                save = PerfMetricsStore._save_ai_stream_report_sync
                def lost_commit(self, *args, **kwargs):
                    assert save(self, *args, **kwargs) is True
                    raise ConnectionError("Controlled index acknowledgement loss")
                patch.setattr(PerfMetricsStore, "_save_ai_stream_report_sync", lost_commit)
                uncertain = await service().index_ai_stream_history(session_id, original.id)
                assert uncertain.status == "failed" and uncertain.retryable
            assert len(await store.list_ai_stream_reports(project_id=project)) == 1
            saved = await asyncio.gather(*(service().index_ai_stream_history(session_id, original.id) for _ in range(2)))
            assert all(row.status == "saved" and not row.retryable for row in saved)
            history = await PerfMetricsStore(settings).list_ai_stream_reports(project_id=project)
            assert len(history) == 1 and history[0]["run_id"] == original.id
            assert history[0]["metrics"] == original.output_payload["metrics"]
            assert history[0]["source"]["case_source"]["case_version_id"] == p.formal.version.id
            other_session = await p.s.h.store.get_session(p.s.h.session_id)
            assert other_session.id != session_id and other_session.project_id == project
            with pytest.raises(KeyError):
                await service().index_ai_stream_history(other_session.id, original.id)
            page = await service().list_reports_page(limit=100)
            entry = next(row for row in page.items if row.session.id == session_id)
            assert entry.report_meta["ready"] and entry.report_meta["tool_job_id"] == original.id
            assert entry.report_meta["metrics_persistence"]["status"] == "not_configured"
            assert (await objects.read_object_uri(artifact["path"]))["content"] == raw
            assert await p.h.jobs.get_job(original.id) == original
            assert await p.s.calls.snapshot(p.s.binding) == p.ledger
            assert len(p.sends) == 5
            (tmp_path / "history-index-consumer.json").write_text(json.dumps({"transport": transport,
                "object_unavailable": failed.model_dump(), "damaged": damaged.model_dump(),
                "lost_ack": uncertain.model_dump(), "saved": [row.model_dump() for row in saved],
                "history": history, "original_metrics_persistence": original.output_payload["metrics_persistence"],
                "report_meta": entry.report_meta, "http_calls": len(p.sends)}, default=str, indent=2), encoding="utf-8")
        finally:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {store._table}")
    await run_formal(formal_harness, tmp_path, transport, "approved", after_approved=check)
