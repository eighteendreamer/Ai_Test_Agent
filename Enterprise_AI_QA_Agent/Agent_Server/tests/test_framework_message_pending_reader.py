"""A settled ordinary wait has original read material, never execution rights."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_original_settled_wait_has_exact_read_material_without_execution(ordinary_pending_message, tmp_path):
    from src.runtime.framework_message_pending_reader import read_pending_message, require_pending_tool_originals

    h = ordinary_pending_message
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    read = await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=adapter.open_native_reader)
    assert read.execution_authority is False
    assert read.source == h.pending_source
    assert read.graph_input_asset.model_dump(mode="json") == h.pending_graph_input
    assert len(read.tool_jobs) == 2 and all(job.status.value == "completed" for job in read.tool_jobs)
    assert {job.input_payload["value"] for job in read.tool_jobs} == {"A", "B"}
    assert next(job for job in read.tool_jobs if job.input_payload["value"] == "B").output_payload == {}
    assert len(read.tool_materials) == 1 and read.tool_materials[0].record.input == {"value": "A"}
    assert {job.metadata["framework_native_task"]["graph_task_id"] for job in read.tool_jobs} == {
        task.id for task in read.native_read.snapshot.tasks}
    assert read.checkpoint_event_prefix.schema_version == 2
    assert read.checkpoint_event_prefix.checkpoint_id == read.native_read.proof.checkpoint_id
    assert read.event_log and not any(event["type"] in {"runtime.turn_completed", "runtime.event_log_completed"}
        for event in read.event_log)

    # Negative facts come from copies of this exact real failing checkpoint,
    # not a different idealised graph or name/index-based task mapping.
    rejected = []
    for changed in ("missing_position", "wrong_task", "wrong_source", "wrong_arguments", "wrong_binding",
                    "unknown_format", "nested_domain_identity", "unknown_effect", "missing_terminal_time", "missing_job", "native_error",
                    "native_interrupt", "nested_task", "non_tool_task", "missing_sibling_result"):
        jobs = deepcopy(read.tool_jobs)
        native = deepcopy(read.native_read)
        selected = jobs[0]
        if changed == "missing_position":
            selected.metadata.pop("framework_native_task")
        elif changed in {"wrong_task", "wrong_source", "wrong_arguments", "wrong_binding", "unknown_format"}:
            key, value = {"wrong_task": ("graph_task_id", "foreign"), "wrong_source": ("source_message_id", "foreign"),
                "wrong_arguments": ("arguments", {"value": "foreign"}), "wrong_binding": ("binding_fingerprint", "f" * 64),
                "unknown_format": ("format_version", "future")}[changed]
            selected.metadata["framework_native_task"][key] = value
        elif changed == "nested_domain_identity":
            selected.metadata["framework_child_execution"] = {
                "checkpoint_namespace": "agent:research|tools:task",
                "graph_task_id": "task",
                "task_path": "tools",
                "thread_id": h.binding.thread_id,
                "binding_fingerprint": h.binding.fingerprint,
            }
        elif changed == "unknown_effect":
            from src.schemas.tool_job import ToolJobStatus
            selected.status = ToolJobStatus.running
        elif changed == "missing_terminal_time":
            selected.completed_at = None
        elif changed == "missing_job":
            jobs = jobs[:-1]
        else:
            task = native.snapshot.tasks[0]
            if changed == "native_error":
                task = task._replace(error="original unresolved error")
            elif changed == "native_interrupt":
                from langgraph.types import Interrupt
                task = task._replace(interrupts=(Interrupt(value="unresolved", id="original-interrupt"),))
            elif changed == "nested_task":
                task = task._replace(state=native.snapshot._replace(tasks=(), next=()))
            elif changed == "non_tool_task":
                task = task._replace(name="model")
            else:
                completed = next(item for item in native.snapshot.tasks if item.result is not None)
                task = completed._replace(result={"messages": []})
                native = replace(native, snapshot=native.snapshot._replace(tasks=tuple(
                    task if item.id == completed.id else item for item in native.snapshot.tasks)))
            if changed != "missing_sibling_result":
                native = replace(native, snapshot=native.snapshot._replace(tasks=(task, *native.snapshot.tasks[1:])))
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            require_pending_tool_originals(read.graph_input_asset, h.binding, native, jobs,
                event_log=read.event_log, projected_outputs=read.projected_outputs)
        rejected.append(changed)
    assert len(rejected) == 15
    assert h.pending_stages.get(h.owner.id, h.session_id) == stage
    assert await h.tasks.get(h.owner.id) == h.expired
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    (tmp_path / "pending-message-originals.json").write_text(json.dumps({
        "native_proof": read.native_read.proof.model_dump(mode="json"),
        "prefix_sha256": read.checkpoint_event_prefix.prefix_sha256,
        "model_calls_sha256": read.model_calls_sha256, "tool_jobs_sha256": read.tool_jobs_sha256,
        "tool_job_ids": [job.id for job in read.tool_jobs], "event_count": len(read.event_log),
        "settled_sibling_materials": len(read.tool_materials), "negative_facts_rejected": rejected,
        "model_requests": len(h.pending_requests), "effects": len(h.effects),
        "execution_authority": read.execution_authority, "continuation_admission_implemented": False,
    }, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("changed", ["job", "event", "model", "producer"])
async def test_pending_reader_rechecks_database_originals_after_native_io(ordinary_pending_message, changed):
    from contextlib import asynccontextmanager
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_pending_reader import read_pending_message

    h = ordinary_pending_message
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    changed_originals = {}

    @asynccontextmanager
    async def read_then_change(*args, **kwargs):
        async with adapter.open_native_reader(*args, **kwargs) as opened:
            yield opened
        # Same real PG drift pattern as the existing terminal result reader.
        # Only fixture-owned rows are changed, never shared business objects.
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            if changed == "job":
                cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET summary='read drift' "
                    "WHERE session_id=%s AND turn_id=%s", (h.session_id, h.binding.turn_id))
            elif changed == "event":
                cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=payload || %s::jsonb "
                    "WHERE session_id=%s AND type='runtime.turn_started'", (json.dumps({"read_drift": True}), h.session_id))
            elif changed == "model":
                cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{phase}}','\"unknown\"'::jsonb) "
                    "WHERE binding_id=%s", (h.binding.binding_id,))
            else:
                cur.execute(f"UPDATE {h.settings.database.postgres_agent_task_table} SET attempt_id='foreign-attempt' "
                    "WHERE id=%s", (h.owner.id,))
            assert cur.rowcount > 0
        changed_originals["jobs"] = [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)]
        changed_originals["events"] = await h.store.list_events(h.session_id)
        changed_originals["task"] = await h.tasks.get(h.owner.id)

    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=read_then_change)
    assert h.pending_stages.get(h.owner.id, h.session_id) == stage
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == changed_originals["jobs"]
    assert await h.store.list_events(h.session_id) == changed_originals["events"]
    assert await h.tasks.get(h.owner.id) == changed_originals["task"]
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
