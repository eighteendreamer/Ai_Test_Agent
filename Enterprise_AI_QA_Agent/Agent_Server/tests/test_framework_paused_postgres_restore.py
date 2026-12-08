"""Resume an actual paused graph from an owned restored PostgreSQL database."""
from __future__ import annotations

import asyncio
import json
import multiprocessing
from types import SimpleNamespace

from fastapi import FastAPI
import httpx
import pytest

from src.api.routes.sessions import router
from src.application.runtime.tool_job_service import ToolJobService
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.framework_database_backup_inventory import (
    backup_postgres_database_with_inventory, capture_database_backup_inventory,
)
from src.runtime.framework_postgres_backup import restore_postgres_database
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests.framework_worker_diagnostics import native_pause_resume_worker_process
from tests.test_agent_task_dispatch import harness, build_services
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_pause_lifecycle import paused_application_material
from tests.test_framework_approval_continuation import receipt
from tests.test_framework_postgres_backup import (
    backup_databases, postgres_commands, database_rows, inspect_in_new_process,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
@pytest.mark.parametrize("paused_application_material", [True, False], indirect=True)
async def test_restored_pause_resumes_original_graph_in_cold_worker(
    paused_application_material, backup_databases, postgres_commands, tmp_path,
):
    h = paused_application_material
    producer = h.pause_producer
    await h.tasks.finish(producer, status="paused", result_status="paused")
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    final_tool = not h.expected_pause_ids
    assert snapshot.graph_state["pending_turn"]["native_pause"]["boundary"] == (
        "before_model" if final_tool else "waiting_approval")
    source = RuntimeCheckpointSource.model_validate(
        producer.runtime_owner.model_dump(exclude={"owner_token"}))
    native = await asyncio.to_thread(inspect_in_new_process, h.settings, source, tmp_path)
    original_rows = await asyncio.to_thread(database_rows, h.settings)
    archive = tmp_path / "paused.dump"
    reference, inventory = await asyncio.to_thread(backup_postgres_database_with_inventory,
        h.settings, archive, dump_command=postgres_commands[0])
    paused_task, = [task for task in inventory.task_references if task.task_id == producer.id]
    assert (paused_task.status, paused_task.result_status) == ("paused", "paused")

    target = h.settings.model_copy(deep=True)
    target.database.postgres_database = backup_databases.target_name
    await asyncio.to_thread(restore_postgres_database, target, archive, reference,
        restore_command=postgres_commands[1])
    assert await asyncio.to_thread(database_rows, target) == original_rows
    assert await asyncio.to_thread(inspect_in_new_process, target, source, tmp_path) == native
    restored_inventory = await capture_database_backup_inventory(target)
    assert [task for task in restored_inventory.task_references if task.task_id == producer.id] == [paused_task]

    restored = SimpleNamespace(settings=target, proposals=h.proposals)
    restored.store, restored.tasks, restored.sessions, restored.dispatcher = build_services(
        target, object(), h.resources)
    assert await restored.store.get_latest_snapshot(h.session_id) == snapshot
    assert receipt(restored, "A") == receipt(h, "A")
    assert receipt(restored, "B") == receipt(h, "B")
    jobs = ToolJobService(PostgresToolJobStore(target))
    original_jobs = await jobs.list_jobs(session_id=h.session_id)
    target.orchestration.agent_task_v2_stream = f"{h.prefix}:restored-pause:v2"
    restored.dispatcher.set_framework_capabilities(
        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service = restored.sessions
    app.state.agent_task_dispatcher = restored.dispatcher
    app.state.settings = target
    app.include_router(router)
    queue = RedisTaskQueue(target.database.redis_url,
        stream=target.orchestration.agent_task_v2_stream,
        group="cross-process-native-resume", client=h.redis)
    process = None
    try:
        await queue.connect()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            request = {"client_request_id": "restored-original-pause"}
            response = await client.post(f"/sessions/{h.session_id}/resume", json=request)
            assert response.status_code == 202, response.text
            successor_id = response.json()["task"]["id"]
            assert response.json()["task"]["parent_task_id"] == producer.id
            assert await PostgresTaskOutbox(target).relay_once(queue) == 1
            result_key = f"{h.prefix}:restored-pause-result"
            process = multiprocessing.get_context("spawn").Process(
                target=native_pause_resume_worker_process,
                args=(target, h.prefix, h.binding, result_key, None, False,
                    None, False, None, False, h.worker_tool_key))
            process.start()
            await asyncio.to_thread(process.join, 90)
            assert not process.is_alive() and process.exitcode == 0
            assert json.loads(await h.redis.get(result_key)) == {
                "processed": 1, "model_calls": int(final_tool)}
            assert await jobs.list_jobs(session_id=h.session_id) == original_jobs
            assert (await restored.tasks.get(successor_id)).status == "completed"
            saved = await restored.store.get_session(h.session_id)
            assert saved.status.value == ("completed" if final_tool else "waiting_approval")
            if final_tool:
                assert saved.metadata["pending_turn"] == {}
            else:
                assert saved.metadata["pending_turn"]["pending_approval_ids"] == h.expected_pause_ids
            after = await restored.store.get_latest_snapshot(h.session_id)
            original_messages = snapshot.graph_state["framework_messages"]
            assert after.graph_state["framework_messages"][:len(original_messages)] == original_messages
            assert receipt(restored, "A") == receipt(h, "A")
            assert receipt(restored, "B") == receipt(h, "B")
            events = await restored.store.list_events(h.session_id)
            assert len([event for event in events if event.type == "turn.completed"
                and event.payload.get("turn_id") == h.binding.turn_id
                and event.payload.get("session_status") == "completed"]) == int(final_tool)
            replay = await client.post(f"/sessions/{h.session_id}/resume", json=request)
            assert replay.status_code == 202 and replay.json()["task"]["id"] == successor_id
            assert await restored.store.list_events(h.session_id) == events
        assert await asyncio.to_thread(database_rows, h.settings) == original_rows
        assert [value for value, _ in h.effects] == (["B", "A"] if final_tool else ["A"])
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
    finally:
        if process is not None:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 10)
            process.close()
        await queue.close()
