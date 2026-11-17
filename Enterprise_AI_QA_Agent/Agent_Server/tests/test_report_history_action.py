"""Read-only report action advertisement; authoritative source stays in POST."""
from copy import deepcopy
from unittest.mock import AsyncMock

import pytest

from src.application.report_service import ReportService
from src.schemas.tool_job import ToolArtifactRecord, ToolJobStatus
from tests.test_ai_stream_history_consumer import source


def listing():
    p=source()
    p.sessions.list_sessions=AsyncMock(return_value=[p.session])
    artifacts=[ToolArtifactRecord(id=str(i),tool_job_id=p.job.id,session_id=p.session.id,
        turn_id=p.job.turn_id,trace_id=p.job.trace_id,tool_key=p.job.tool_key,
        artifact_type=row['type'],path=row.get('path','inline://report'),created_at=p.job.completed_at,
        metadata={'__content_text':row.get('content','')})
        for i,row in enumerate(p.job.output_payload['artifacts'])]
    p.jobs.list_artifacts_for_sessions=AsyncMock(return_value=artifacts)
    p.jobs.list_latest_jobs_for_sessions=AsyncMock(return_value=[p.job])
    p.artifacts=artifacts
    return p


@pytest.mark.asyncio
async def test_configured_list_advertises_exact_original_identity_without_index_or_object_access():
    p=listing(); before=deepcopy(p.job)
    service=ReportService(store=p.sessions,tool_job_service=p.jobs,
        perf_metrics_store=p.metrics,artifact_storage_service=p.objects)
    entry=(await service.list_reports_page()).items[0]
    assert entry.ai_stream_history_action.model_dump(mode='json')=={
        'session_id':p.session.id,'tool_job_id':p.job.id,'source_kind':'ai_stream_sdk'}
    assert entry.report_meta['metrics_persistence']['status']=='not_configured'
    assert p.job==before
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('damage',['disabled','other_mode','no_project','running','old_job','foreign_session','no_original'])
async def test_list_never_advertises_disabled_stale_foreign_or_unready_action(damage):
    p=listing()
    if damage=='other_mode': p.session.mode_key='api_testing'
    elif damage=='no_project': p.session.project_id=None
    elif damage=='running': p.job.status=ToolJobStatus.running
    elif damage=='old_job':
        for row in p.artifacts: row.tool_job_id='previous-job'
    elif damage=='foreign_session': p.job.session_id='other-session'
    elif damage=='no_original':
        p.jobs.list_artifacts_for_sessions.return_value=[r for r in p.artifacts if r.artifact_type!='ai_stream_load_json']
    service=ReportService(store=p.sessions,tool_job_service=p.jobs,
        perf_metrics_store=None if damage=='disabled' else p.metrics,
        artifact_storage_service=None if damage=='disabled' else p.objects)
    entry=(await service.list_reports_page()).items[0]
    assert entry.ai_stream_history_action is None
    p.objects.read_object_uri.assert_not_awaited()
    p.metrics.save_ai_stream_report.assert_not_awaited()
