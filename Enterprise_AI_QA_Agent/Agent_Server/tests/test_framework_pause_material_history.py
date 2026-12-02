"""A continued invocation must retain, but never consume, its old pause result."""
from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.sessions import router
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_continuation import claim_decision, receipt
from tests.test_framework_approval_pause_lifecycle import paused_application_material, commit_original_pause_application


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True}, {"unprojected": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_continued_pause_retains_original_parts_and_isolates_new_result(paused_application_material, monkeypatch):
    h = paused_application_material
    asset = await commit_original_pause_application(h)
    await h.tasks.finish(h.pause_producer, status="paused", result_status="paused")
    original = await h.tasks.get(h.pause_producer.id)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    snapshots = await h.store.list_snapshots(h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    monitor = asyncio.create_task(asyncio.Event().wait())
    monkeypatch.setattr(h.sessions, "_finalize_runtime_result", h.pause_finalizer)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "retained-pause"})
            assert response.status_code == 202, response.text
        task = await h.tasks.claim(response.json()["task"]["id"], worker_id="retained-pause", expected_binding=h.binding)
        assert task.status == "claimed", task.model_dump(mode="json")
        await h.tasks.begin(task, resource_id="retained-pause", fencing_token=1)
        result = await h.sessions.execute_claimed_resume(task, ownership_monitor=monitor)
        expected = "waiting_approval" if h.expected_pause_ids else "completed"
        assert result.session.status.value == expected
        await h.tasks.finish(task, status="completed", result_status=expected)
        if h.expected_pause_ids:
            b = await claim_decision(h, key="B")
            result = await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
            assert result.session.status.value == "completed"
            await h.tasks.finish(b, status="completed", result_status="completed")
        saved = h.stages.get(h.initial_task_id, h.session_id)
        history = saved.paused_invocations[asset.task_id]
        assert history.original_stage["source_manifest"] == stage.source_manifest
        assert history.resumed_by_task_id == task.id
        assert "paused_runtime_result_asset" not in saved.source_manifest
        assert "paused_projection_parts" not in saved.source_manifest
        assert saved.source_manifest["runtime_result_asset"]["task_id"] != asset.task_id
        assert saved.phase == "projected"
        assert await h.tasks.get(original.id) == original
        current_snapshots = {item.id: item for item in await h.store.list_snapshots(h.session_id)}
        assert all(current_snapshots[item.id] == item for item in snapshots)
        current_events = {item.id: item for item in await h.store.list_events(h.session_id, limit=None)}
        assert all(current_events[item.id] == item for item in events)
        assert receipt(h, "A").applied_at is not None and receipt(h, "B").applied_at is not None
        assert sorted(value for value, _ in h.effects) == ["A", "B"]
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
