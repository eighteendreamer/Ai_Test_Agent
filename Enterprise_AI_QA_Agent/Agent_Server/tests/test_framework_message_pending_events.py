"""Retain original acknowledged tool callbacks after the last checkpoint prefix."""
from copy import deepcopy
import json
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_message_pending_reader import read_pending_message
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_pending_read_preserves_original_completed_sibling_callback(ordinary_pending_message, tmp_path):
    h = ordinary_pending_message
    before = await h.store.list_events(h.session_id)
    saved, = [event for event in before if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]
    read = await read_pending_message(h.tasks, h.binding, h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    ids = [event["id"] for event in read.event_log]
    assert saved.id in ids, "Pending read dropped the acknowledged completed sibling callback"
    original = next(event for event in read.event_log if event["id"] == saved.id)
    assert original == {"id": saved.id, "type": saved.type, "timestamp": saved.timestamp.isoformat(), "payload": saved.payload}
    assert [item.event_id for item in read.event_references] == ids
    tail = read.event_log[len(read.checkpoint_event_prefix.events):]
    current_jobs = [item for item in h.pending_original_jobs if item["turn_id"] == h.binding.turn_id]
    requests = [item for item in tail if item["type"] == "tool.execution_requested"]
    completions = [item for item in tail if item["type"] == "tool.execution_completed"]
    assert len(tail) == 3
    assert {item["payload"]["call_id"] for item in requests} == {item["call_id"] for item in current_jobs}
    assert len(completions) == 1 and completions[0]["id"] == saved.id
    request_positions = {item["payload"]["call_id"]: index for index, item in enumerate(tail)
        if item["type"] == "tool.execution_requested"}
    assert request_positions[saved.payload["call_id"]] < tail.index(completions[0])
    assert len(ids) == len(read.checkpoint_event_prefix.events) + len(tail)
    assert all(item.event_sequence > read.checkpoint_event_prefix.events[-1].event_sequence
        for item in read.event_references[len(read.checkpoint_event_prefix.events):])
    assert await h.store.list_events(h.session_id) == before
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs
    assert await h.tasks.get(h.owner.id) == h.expired
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    (tmp_path / "pending-callback-events.json").write_text(json.dumps({
        "event_ids": ids, "prefix_event_count": len(read.checkpoint_event_prefix.events),
        "original_sibling_event_id": saved.id,
        "event_references": [item.model_dump(mode="json") for item in read.event_references],
        "model_requests": 1, "effects": 2, "execution_authority": read.execution_authority,
    }, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("changed", ["missing", "duplicate", "summary", "foreign_call", "unprojected_callback", "unrelated_event"])
async def test_unproven_callback_tail_is_rejected_without_repair(ordinary_pending_message, changed):
    h = ordinary_pending_message
    saved, = [event for event in await h.store.list_events(h.session_id) if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]
    table = h.settings.database.postgres_event_table
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        if changed == "missing":
            cur.execute(f"DELETE FROM {table} WHERE session_id=%s AND id=%s", (h.session_id, saved.id))
        elif changed in {"summary", "foreign_call"}:
            payload = deepcopy(saved.payload)
            payload["message" if changed == "summary" else "call_id"] = "foreign"
            cur.execute(f"UPDATE {table} SET payload=%s::jsonb WHERE session_id=%s AND id=%s",
                (json.dumps(payload), h.session_id, saved.id))
        else:
            payload = deepcopy(saved.payload)
            kind = saved.type
            if changed == "unprojected_callback":
                b = next(job for job in h.pending_original_jobs if job["input_payload"] == {"value": "B"})
                payload.update(step=payload["step"] + 1, call_id=b["call_id"], tool_job_id=b["id"], message=b["summary"])
            elif changed == "unrelated_event":
                kind = "graph.subagent_completed"
                payload["step"] += 1
            cur.execute(f"INSERT INTO {table}(id,session_id,type,timestamp,payload) VALUES(%s,%s,%s,%s,%s::jsonb)",
                (str(uuid4()), h.session_id, kind, saved.timestamp, json.dumps(payload)))
        assert cur.rowcount == 1
    before = await h.store.list_events(h.session_id)
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await read_pending_message(h.tasks, h.binding, h.owner.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    assert await h.store.list_events(h.session_id) == before
    assert h.pending_stages.get(h.owner.id, h.session_id) == stage
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
