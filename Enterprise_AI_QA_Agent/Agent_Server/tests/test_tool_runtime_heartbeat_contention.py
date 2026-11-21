"""Force the original heartbeat SQL to wait behind its native terminal row."""
import asyncio
import hashlib
import json
import logging

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_tool_job_schema_lifecycle import (
    tool_login, restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_tool_runtime_heartbeat_terminal import original


@pytest.mark.asyncio
async def test_original_postgres_heartbeat_waits_for_terminal_commit_then_stops(
        tool_login, original, caplog, tmp_path):
    before, after = original
    settings = tool_login.admin_settings
    await tool_login.original.save_job(before)
    jobs = ToolJobService(tool_login.store)
    runtime = ToolRuntimeService(tool_job_service=jobs, tool_job_heartbeat_interval_seconds=0.001)
    stop, task, retained, blocked = asyncio.Event(), None, None, None
    try:
        with caplog.at_level(logging.INFO):
            with postgres_connect(settings) as transaction, transaction.cursor() as cursor:
                cursor.execute(f"SELECT id FROM {settings.database.postgres_tool_job_table} WHERE id=%s FOR UPDATE",
                    (before.id,))
                assert cursor.fetchone()["id"] == before.id
                cursor.execute("SELECT pg_backend_pid() AS pid")
                blocker = cursor.fetchone()["pid"]
                task = asyncio.create_task(runtime._keep_tool_job_alive(job_id=before.id, stop_event=stop))
                async with asyncio.timeout(10):
                    while blocked is None:
                        assert not task.done()
                        with postgres_connect(settings) as observer, observer.cursor() as probe:
                            probe.execute("SET TRANSACTION READ ONLY")
                            probe.execute("SELECT pid,wait_event,query FROM pg_stat_activity "
                                "WHERE datname=current_database() AND wait_event='transactionid' "
                                "AND %s=ANY(pg_blocking_pids(pid))", (blocker,))
                            blocked = probe.fetchone()
                        if blocked is None:
                            await asyncio.sleep(0.01)
                assert blocked["query"].startswith(
                    f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE id=")
                assert blocked["query"].endswith("FOR UPDATE")
                tool_login.original.save_job_in_transaction(cursor, after)
                cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
                    "WHERE id=%s", (before.id,))
                retained = cursor.fetchone()["row"]
            # The original SQL now obtains the row, rejects status != running,
            # and the same supervisor reads that original terminal fact.
            await asyncio.wait_for(asyncio.shield(task), timeout=10)
            assert not [row for row in caplog.records if row.message == "tool_job_heartbeat_failed"]
            stopped, = [row for row in caplog.records if row.message == "tool_job_heartbeat_stopped"]
            assert stopped.tool_job_id == before.id and stopped.status == "completed"
            with postgres_connect(settings) as observer, observer.cursor() as cursor:
                cursor.execute("SET TRANSACTION READ ONLY")
                cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
                    "WHERE id=%s", (before.id,))
                assert cursor.fetchone()["row"] == retained
            (tmp_path / "heartbeat-sql-contention.json").write_text(json.dumps({
                "scope": "original PostgreSQL heartbeat SQL and supervisor",
                "blocked_backend": dict(blocked), "blocker_pid": blocker,
                "original_job_id": before.id, "terminal_status": retained["status"],
                "terminal_row_sha256": hashlib.sha256(json.dumps(retained, sort_keys=True).encode()).hexdigest(),
                "heartbeat_stopped_status": stopped.status, "original_row_unchanged": True,
            }, indent=2), encoding="utf-8")
    finally:
        stop.set()
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
