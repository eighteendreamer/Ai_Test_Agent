from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request

from src.schemas.report import ReportHistoryIndexResult, ReportListPage


router = APIRouter(prefix="/reports", tags=["reports"])


@router.get("", response_model=ReportListPage)
async def list_reports(request: Request, limit: int = 10, offset: int = 0):
    return await request.app.state.report_service.list_reports_page(
        limit=limit,
        offset=offset,
    )


@router.post("/sessions/{session_id}/jobs/{tool_job_id}/ai-stream-history", response_model=ReportHistoryIndexResult)
async def index_ai_stream_history(session_id: str, tool_job_id: str, request: Request):
    service = request.app.state.report_service
    if not service.ai_stream_history_enabled:
        raise HTTPException(status_code=404, detail="SDK history action is not configured")
    try:
        return await service.index_ai_stream_history(session_id, tool_job_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Original SDK report not found") from None
