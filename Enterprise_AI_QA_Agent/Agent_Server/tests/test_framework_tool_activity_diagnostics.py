"""Original Tool activity failures retain their clocks without changing writes."""
from datetime import datetime, timedelta, timezone
import json

import pytest

from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_tool_activity import read_tool_activity
from src.schemas.tool_job import ToolJobStatus
from tests.test_framework_tool_activity import tool_activity_harness, model_calls_harness, harness


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["reverse_time", "job_state"])
async def test_rejected_tool_journal_logs_original_boundaries_without_repair(tool_activity_harness, caplog, changed):
    h = tool_activity_harness
    original = h.job.metadata["framework_tool_activity"]
    if changed == "reverse_time":
        original["events"][0]["observed_at"] = (datetime.now(timezone.utc) + timedelta(minutes=1)).isoformat()
    else:
        original["events"][0]["status"] = "waiting_approval"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET metadata="
            "jsonb_set(metadata,'{framework_tool_activity}',%s::jsonb) WHERE id=%s",
            (json.dumps(original), h.job.id))
    with framework_owner_scope(h.owner):
        saved = await h.jobs.claim_execution(h.job.id)
    assert saved.status == ToolJobStatus.running
    assert saved.metadata["framework_tool_activity"] == original
    assert await h.jobs.get_job(saved.id) == saved
    with pytest.raises(ValueError):
        read_tool_activity(saved)

    rejected, = [row for row in caplog.records if row.message == "framework_tool_activity_record_rejected"]
    assert (rejected.tool_job_id, rejected.binding_id, rejected.previous_status, rejected.status) == (
        h.job.id, h.binding.binding_id, "queued", "running")
    assert rejected.activity_event_count == 1 and rejected.automatic_replay is False
    observed = datetime.fromisoformat(rejected.activity_observed_at)
    assert observed.tzinfo is not None
    boundary, = [row for row in caplog.records if row.message == "framework_tool_activity_original_boundary"]
    ContextFilter().filter(boundary)
    rendered = ContextFormatter(LOG_FORMAT).format(boundary)
    scalar = json.loads(rendered.split(" diagnostics=", 1)[1])
    assert scalar == {
        "tool_job_id": h.job.id, "binding_id": h.binding.binding_id,
        "activity_boundary_index": 1, "activity_status": original["events"][0]["status"],
        "activity_observed_at": datetime.fromisoformat(original["events"][0]["observed_at"]).isoformat(),
        "activity_output_observed": False, "automatic_replay": False}
    if changed == "reverse_time":
        assert observed < datetime.fromisoformat(scalar["activity_observed_at"])


def test_unparseable_journal_diagnostics_never_render_the_raw_candidate(caplog):
    from src.core.config import get_settings
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore

    class Cursor:
        def execute(self, statement, params=None):
            assert statement == "SELECT clock_timestamp() AS observed_at"
        def fetchone(self):
            return {"observed_at": datetime.now(timezone.utc)}

    previous = {"id": "job", "status": "queued", "session_id": "session", "turn_id": "turn",
        "metadata": {"framework_binding_id": "binding", "framework_tool_activity": {
            "schema_version": 99, "events": [{"private": "PRIVATE_TOOL_BODY_MUST_NOT_APPEAR"}]}}}
    current = {**previous, "status": "running", "metadata": dict(previous["metadata"])}
    store = PostgresToolJobStore(get_settings().model_copy(deep=True))
    store._record_activity(Cursor(), previous, current)
    assert current["metadata"] == previous["metadata"]
    boundary, = [row for row in caplog.records if row.message == "framework_tool_activity_original_boundary"]
    assert boundary.activity_boundary_index == 1 and boundary.activity_status == "<unsupported>"
    ContextFilter().filter(boundary)
    rendered = ContextFormatter(LOG_FORMAT).format(boundary)
    assert "PRIVATE_TOOL_BODY_MUST_NOT_APPEAR" not in rendered + caplog.text
