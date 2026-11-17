"""Explicit report indexing consumes original bytes; it has no execution port."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.application.report_service import ReportService
from src.schemas.tool_job import ToolArtifactRecord
from tests.test_ai_stream_history import original_job
from tests.test_report_service import _session


def source():
    job, measurement, project = original_job()
    session = _session(job.session_id, {})
    session.project_id, session.mode_key = project, "performance_testing"
    jobs = SimpleNamespace(get_job=AsyncMock(return_value=job))
    sessions = SimpleNamespace(get_session=AsyncMock(return_value=session))
    objects = SimpleNamespace(read_object_uri=AsyncMock(return_value={"content": measurement}))
    metrics = SimpleNamespace(save_ai_stream_report=AsyncMock(return_value=True))
    return SimpleNamespace(job=job, measurement=measurement, session=session,
        jobs=jobs, sessions=sessions, objects=objects, metrics=metrics)


def consumer(p, *, configured=True):
    if not configured:
        return ReportService(store=p.sessions, tool_job_service=p.jobs)
    return ReportService(store=p.sessions, tool_job_service=p.jobs,
        perf_metrics_store=p.metrics, artifact_storage_service=p.objects)


@pytest.mark.asyncio
async def test_explicit_consumer_reads_original_bytes_and_keeps_signed_report_unchanged():
    p = source()
    before = deepcopy(p.job)
    result = await consumer(p).index_ai_stream_history(p.session.id, p.job.id)
    assert result.status == "saved" and not result.retryable
    assert result.tool_job_id == p.job.id and result.source_kind == "ai_stream_sdk"
    p.objects.read_object_uri.assert_awaited_once_with(p.job.output_payload["artifacts"][0]["path"])
    p.metrics.save_ai_stream_report.assert_awaited_once_with(p.job.id,
        measurement=p.measurement, project_id=p.session.project_id)
    assert p.job == before
    assert p.job.output_payload["metrics_persistence"]["status"] == "not_configured"


@pytest.mark.asyncio
async def test_default_consumer_does_not_enable_production_indexing():
    p = source()
    result = await consumer(p, configured=False).index_ai_stream_history(p.session.id, p.job.id)
    assert result.status == "not_configured" and not result.retryable
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing_session", "missing_job", "other_session", "other_job"])
async def test_missing_or_mismatched_source_is_rejected_before_object_access(damage):
    p = source()
    if damage == "missing_session": p.sessions.get_session.return_value = None
    elif damage == "missing_job": p.jobs.get_job.return_value = None
    elif damage == "other_session": p.session.id = "foreign-session"
    else: p.job.id = "foreign-job"
    with pytest.raises(KeyError, match="Original SDK report not found"):
        await consumer(p).index_ai_stream_history("fixture-session", original_job()[0].id)
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["project", "mode", "running", "http", "missing_artifact", "duplicate_artifact", "local_path"])
async def test_invalid_source_cannot_read_objects_or_write_an_index(damage):
    p = source()
    if damage == "project": p.session.project_id = None
    elif damage == "mode": p.session.mode_key = "api_testing"
    elif damage == "running": p.job.status = "running"
    elif damage == "http": p.job.input_payload = {"action": "report"}
    elif damage == "missing_artifact": p.job.output_payload["artifacts"] = []
    elif damage == "duplicate_artifact": p.job.output_payload["artifacts"].append(deepcopy(p.job.output_payload["artifacts"][0]))
    else: p.job.output_payload["artifacts"][0]["path"] = "C:/private/load.json"
    result = await consumer(p).index_ai_stream_history(p.session.id, p.job.id)
    assert result.status == "failed" and not result.retryable
    assert result.reason == "original_source_invalid"
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["object", "false", "exception"])
async def test_unconfirmed_index_is_retryable_without_changing_source_or_leaking_errors(fault, caplog):
    p = source()
    before = deepcopy(p.job)
    marker = "PRIVATE_HISTORY_CONSUMER_ERROR"
    if fault == "object": p.objects.read_object_uri.side_effect = OSError(marker)
    elif fault == "false": p.metrics.save_ai_stream_report.return_value = False
    else: p.metrics.save_ai_stream_report.side_effect = RuntimeError(marker)
    service = consumer(p)
    failed = await service.index_ai_stream_history(p.session.id, p.job.id)
    assert failed.status == "failed" and failed.retryable
    assert failed.reason == "history_index_unconfirmed"
    assert marker not in caplog.text + failed.model_dump_json()
    p.objects.read_object_uri.side_effect = None
    p.metrics.save_ai_stream_report.side_effect = None
    p.metrics.save_ai_stream_report.return_value = True
    assert (await service.index_ai_stream_history(p.session.id, p.job.id)).status == "saved"
    assert p.job == before


@pytest.mark.asyncio
async def test_indexing_cancellation_propagates_and_does_not_claim_saved(caplog):
    p = source()
    p.objects.read_object_uri.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await consumer(p).index_ai_stream_history(p.session.id, p.job.id)
    p.metrics.save_ai_stream_report.assert_not_awaited()
    assert any(row.getMessage() == "report_ai_history_index_cancelled" for row in caplog.records)


@pytest.mark.asyncio
async def test_report_list_stays_read_only_even_with_index_ports_configured():
    p = source()
    artifacts = [ToolArtifactRecord(id=str(i), tool_job_id=p.job.id, session_id=p.session.id,
        turn_id=p.job.turn_id, trace_id=p.job.trace_id, tool_key=p.job.tool_key,
        artifact_type=row["type"], path=row.get("path", "inline://report"), created_at=p.job.completed_at,
        metadata={"__content_text": row.get("content", "")})
        for i, row in enumerate(p.job.output_payload["artifacts"])]
    p.sessions.list_sessions = AsyncMock(return_value=[p.session])
    p.jobs.list_artifacts_for_sessions = AsyncMock(return_value=artifacts)
    p.jobs.list_latest_jobs_for_sessions = AsyncMock(return_value=[p.job])
    before = deepcopy(p.job)
    page = await consumer(p).list_reports_page()
    assert page.items[0].report_meta["ready"]
    assert page.items[0].report_meta["metrics_persistence"]["status"] == "not_configured"
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()
    assert p.job == before
