"""Original §688 heartbeat CAS lost to the same native terminal commit."""
import asyncio
from contextlib import asynccontextmanager
import json
import logging
from pathlib import Path

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.tool_job import ToolJobRecord, ToolJobStatus


@pytest.fixture
def original():
    value = json.loads((Path(__file__).parent / "fixtures/tool_heartbeat_terminal_race.json").read_text(
        encoding="utf-8"))
    assert value["scope"] == "original_heartbeat_state_only"
    assert value["provenance"]["original_response_status"] == 503
    before = ToolJobRecord.model_validate(value["running"])
    after = ToolJobRecord.model_validate(value["completed"])
    assert before.id == after.id and before.status == ToolJobStatus.running
    assert before.completed_at is None and after.status == ToolJobStatus.completed
    assert after.completed_at is not None
    return before, after


@asynccontextmanager
async def observed_beat(jobs, monkeypatch, *, while_blocked=None, expect_stopped=False):
    """Hold the original heartbeat until the competing storage state is saved."""
    entered, release, returned, stop = (asyncio.Event() for _ in range(4))
    heartbeat = jobs.heartbeat
    calls = []

    async def blocked(job_id):
        calls.append(job_id)
        entered.set()
        await release.wait()
        try:
            return await heartbeat(job_id)
        finally:
            returned.set()

    monkeypatch.setattr(jobs, "heartbeat", blocked)
    runtime = ToolRuntimeService(tool_job_service=jobs, tool_job_heartbeat_interval_seconds=0.001)
    task = asyncio.create_task(runtime._keep_tool_job_alive(job_id="heartbeat-original-job", stop_event=stop))
    try:
        await asyncio.wait_for(entered.wait(), timeout=10)
        if while_blocked is not None:
            await while_blocked()
        release.set()
        await asyncio.wait_for(returned.wait(), timeout=10)
        if expect_stopped:
            # The PostgreSQL read runs on its original thread bridge; wait
            # for actual supervision completion instead of one event-loop turn.
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
        else:
            await asyncio.sleep(0)
        yield task, calls
    finally:
        stop.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_original_inflight_heartbeat_does_not_report_a_completed_job_as_missing(
        original, monkeypatch, caplog):
    before, after = original
    store = InMemoryToolJobStore()
    await store.save_job(before)
    jobs = ToolJobService(store)
    retained = []

    async def commit_original():
        await store.save_job(after)
        retained.append(after.model_dump(mode="json"))

    probe = observed_beat(jobs, monkeypatch, while_blocked=commit_original, expect_stopped=True)
    with caplog.at_level(logging.INFO):
        async with probe as (task, calls):
            assert not [r for r in caplog.records if r.message == "tool_job_heartbeat_failed"]
            assert task.done() and calls == [before.id]
            record, = [r for r in caplog.records if r.message == "tool_job_heartbeat_stopped"]
            assert record.tool_job_id == before.id and record.status == "completed"
            assert (await jobs.get_job(before.id)).model_dump(mode="json") == retained[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    ToolJobStatus.partial, ToolJobStatus.failed, ToolJobStatus.denied, ToolJobStatus.cancelled,
    ToolJobStatus.waiting_approval, ToolJobStatus.waiting_resource, ToolJobStatus.waiting_children,
])
async def test_existing_terminal_and_parked_states_stop_only_their_supervisor(
        original, monkeypatch, caplog, status):
    # Derived contract cases; only the completed race above is the captured row.
    before, after = original
    after = after.model_copy(update={"status": status,
        "completed_at": None if status.value.startswith("waiting_") else after.completed_at}, deep=True)
    store = InMemoryToolJobStore()
    await store.save_job(before)
    jobs = ToolJobService(store)
    async def commit():
        await store.save_job(after)
    probe = observed_beat(jobs, monkeypatch, while_blocked=commit, expect_stopped=True)
    with caplog.at_level(logging.INFO):
        async with probe as (task, calls):
            assert task.done() and calls == [before.id]
            assert not [r for r in caplog.records if r.message == "tool_job_heartbeat_failed"]
            record, = [r for r in caplog.records if r.message == "tool_job_heartbeat_stopped"]
            assert record.status == status.value and (await jobs.get_job(before.id)).status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("status", [
    ToolJobStatus.running, ToolJobStatus.queued, ToolJobStatus.resume_requested, ToolJobStatus.retry_requested,
])
async def test_unexplained_rejected_heartbeat_stays_visible_without_claiming_deletion(
        original, monkeypatch, caplog, status):
    before, _ = original
    store = InMemoryToolJobStore()
    await store.save_job(before.model_copy(update={"status": status}, deep=True))
    jobs = ToolJobService(store)
    async def rejected(job_id):
        return None
    monkeypatch.setattr(jobs, "heartbeat", rejected)
    probe = observed_beat(jobs, monkeypatch)
    async with probe as (task, calls):
        assert not task.done() and calls == [before.id]
        record, = [r for r in caplog.records if r.message == "tool_job_heartbeat_failed"]
        assert "heartbeat was rejected" in str(record.exc_info[1])
        assert "disappeared" not in str(record.exc_info[1])
        assert (await jobs.get_job(before.id)).status == status


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["missing", "transport", "read"])
async def test_missing_storage_and_transport_failures_are_not_silenced(
        original, monkeypatch, caplog, failure):
    before, after = original
    store = InMemoryToolJobStore()
    if failure != "missing":
        await store.save_job(after)
    jobs = ToolJobService(store)
    async def failed(job_id):
        raise OSError("controlled heartbeat transport failure")
    async def failed_read(job_id):
        raise OSError("controlled heartbeat read failure")
    if failure == "transport":
        monkeypatch.setattr(jobs, "heartbeat", failed)
    if failure == "read":
        monkeypatch.setattr(jobs, "get_job", failed_read)
    probe = observed_beat(jobs, monkeypatch)
    async with probe as (task, calls):
        assert not task.done() and calls == [before.id]
        record, = [r for r in caplog.records if r.message == "tool_job_heartbeat_failed"]
        assert ("disappeared" if failure == "missing" else "controlled heartbeat " + failure) in str(
            record.exc_info[1])
