"""Real PostgreSQL CAS and read retain the captured native terminal row."""
import logging

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from tests.test_tool_job_schema_lifecycle import (
    tool_login, restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_tool_runtime_heartbeat_terminal import original, observed_beat


@pytest.mark.asyncio
async def test_postgres_terminal_cas_stops_supervision_without_changing_original_row(
        tool_login, original, monkeypatch, caplog):
    before, after = original
    await tool_login.original.save_job(before)
    jobs = ToolJobService(tool_login.store)
    retained = []

    async def commit_original():
        await tool_login.original.save_job(after)
        retained.append((await jobs.get_job(after.id)).model_dump(mode="json"))

    with caplog.at_level(logging.INFO):
        async with observed_beat(jobs, monkeypatch, while_blocked=commit_original,
                expect_stopped=True) as (task, calls):
            assert not [r for r in caplog.records if r.message == "tool_job_heartbeat_failed"]
            assert task.done() and calls == [before.id]
            record, = [r for r in caplog.records if r.message == "tool_job_heartbeat_stopped"]
            assert record.tool_job_id == before.id and record.status == "completed"
            assert (await jobs.get_job(before.id)).model_dump(mode="json") == retained[0]
