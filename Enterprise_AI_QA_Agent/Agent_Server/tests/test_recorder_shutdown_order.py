"""Shutdown intent must precede resource recovery, even when its write fails."""
import pytest

from test_recorder_session_service import _service,_launch_until_ready
from src.schemas.recording import RecordingStatus


@pytest.mark.asyncio
async def test_shutdown_persists_its_reason_before_closing_driver():
    service,store,_,bridge,drivers=_service()
    recording_id=await _launch_until_ready(service,bridge,drivers)
    driver=drivers[recording_id]
    close=driver.close
    observed=[]
    async def capture():
        session=store.sessions[recording_id]
        observed.append((session.status,session.finalize_metrics.get("failure_reason")))
        await close()
    driver.close=capture
    await service.close()
    assert observed==[(RecordingStatus.failed,"server_shutdown")]


@pytest.mark.asyncio
async def test_shutdown_database_failure_still_stops_driver_and_reports_failure():
    service,store,_,bridge,drivers=_service()
    recording_id=await _launch_until_ready(service,bridge,drivers)
    store.update_error=RuntimeError("controlled shutdown status write failure")
    try:
        with pytest.raises(RuntimeError,match="status write failure"):
            await service.close()
        assert drivers[recording_id].closed
    finally:
        store.update_error=None
        await service.close()
