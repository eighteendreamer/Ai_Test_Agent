"""Public controls around a real approved tool and its native checkpoint."""
from __future__ import annotations

import asyncio
import multiprocessing

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.sessions import router
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.schemas.framework_graph_input import parse_graph_input_asset
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_continuation import claim_decision, receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_worker", [False, True, "kill"])
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_public_pause_finishes_final_approved_tool_then_resumes_same_native_graph(
    prepared_approval_runtime, cold_worker, monkeypatch,
):
    h = prepared_approval_runtime
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    monitor = asyncio.create_task(asyncio.Event().wait())
    entered, release = asyncio.Event(), asyncio.Event()
    execution = None
    pause_probe = None
    process = None
    queue = None
    try:
        b = await claim_decision(h)
        await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
        await h.tasks.finish(b, status="completed", result_status="waiting_approval")
        handle = h.runtime._tool_runtime_service._handlers["inspect_value"]

        async def gated_handle(arguments, context):
            assert arguments["value"] == "A"
            entered.set()
            await release.wait()
            return await handle(arguments, context)

        monkeypatch.setitem(h.runtime._tool_runtime_service._handlers, "inspect_value", gated_handle)
        a = await claim_decision(h, key="A")

        async def pause_probe():
            return await h.tasks.pause_request(a.id)

        # The same durable probe used by Dispatcher, with no invented pause
        # result. Worker/resource lifecycle is a separate acceptance boundary.
        h.runtime.register_pause_probe(h.session_id, pause_probe)
        execution = asyncio.create_task(h.sessions.execute_claimed_approval(a, ownership_monitor=monitor))
        await asyncio.wait_for(entered.wait(), 15)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/pause", json={
                "reason": "finish final approved tool before next model", "source": "test"})
            assert response.status_code == 200, response.text
            assert response.json()["control_state"] == "pause_requested"
            assert not execution.done() and [value for value, _ in h.effects] == ["B"]
            release.set()
            paused = await execution
            assert paused.session.status.value == "paused"
            assert [value for value, _ in h.effects] == ["B", "A"]
            assert receipt(h, "A").applied_at is not None
            await h.tasks.finish(a, status="paused", result_status="paused")
            h.runtime.unregister_pause_probe(h.session_id, pause_probe)
            pause_probe = None
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.graph_state["pending_turn"]["native_pause"]["boundary"] == "before_model"
            stage = h.stages.get(h.initial_task_id, h.session_id)
            original = parse_graph_input_asset(stage.source_manifest["approval_graph_inputs"][a.id]["graph_input_asset"])
            assert original.runtime_preparation.identity.snapshot_id == snapshot.id
            assert stage.schema_version == 37 and "runtime_result_asset" not in stage.source_manifest
            resumed = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "approval-pause-continue"})
            assert resumed.status_code == 202, resumed.text
            successor_id = resumed.json().get("task_id") or resumed.json().get("id") or resumed.json().get("task", {}).get("id")
            assert successor_id, resumed.text
            successor = None
            if cold_worker:
                from tests.framework_worker_diagnostics import framework_worker_process

                h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:approval-pause-cold:v2"
                queue = RedisTaskQueue(h.settings.database.redis_url,
                    stream=h.settings.orchestration.agent_task_v2_stream,
                    group="control-v2", client=h.redis)
                await queue.connect()
                pause_at = "before_resume" if cold_worker == "kill" else "none"
                process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                    args=(h.settings, h.prefix, h.binding, pause_at, None, h.worker_tool_key))
                process.start()
                ready = await h.redis.blpop(f"{h.prefix}:framework-worker-ready", timeout=60)
                assert ready is not None and ready[1] == "ready"
                from tests.test_framework_approval_recovery import outbox

                await queue.enqueue(outbox(h, successor_id)["payload"])
                if cold_worker == "kill":
                    try:
                        reached = await h.redis.blpop(f"{h.prefix}:control:entered", timeout=90)
                    except Exception as exc:
                        raise AssertionError(
                            f"manual_resume worker gate failed: alive={process.is_alive()} "
                            f"exitcode={process.exitcode} error={type(exc).__name__}"
                        ) from exc
                    assert reached is not None and reached[1] == "before_resume"
                    running = await h.tasks.get(successor_id)
                    assert running.status == "running"
                    process.terminate()
                    await asyncio.to_thread(process.join, 15)
                    assert not process.is_alive() and process.exitcode != 0
                    assert await h.tasks.renew_turn_execution(h.session_id, running.lease_token, 0)
                    expired = await h.tasks.claim(successor_id, worker_id="approval-pause-expiry", expected_binding=h.binding)
                    assert expired.status == "recovery_required", expired.model_dump(mode="json")
                    successor = expired
                else:
                    await asyncio.to_thread(process.join, 60)
                    assert not process.is_alive() and process.exitcode == 0
                    successor = await h.tasks.get(successor_id)
                    assert successor.status == "completed", successor.model_dump(mode="json")
            else:
                successor = await h.tasks.claim(successor_id, worker_id="approval-pause-resume", expected_binding=h.binding)
                assert successor.status == "claimed", {"status": successor.status, "error_code": successor.error_code,
                    "result_status": successor.result_status, "reference_id": successor.reference_id,
                    "parent_task_id": successor.parent_task_id}
                await h.tasks.begin(successor, resource_id="approval-pause-test", fencing_token=5)
                final = await h.sessions.execute_claimed_resume(successor, ownership_monitor=monitor)
                await h.tasks.finish(successor, status="completed", result_status="completed")
                assert final.session.status.value == "completed"
            assert [value for value, _ in h.effects] == ["B", "A"]
            if cold_worker == "kill":
                assert not [item for item in await h.store.list_events(h.session_id)
                    if item.type == "turn.completed" and item.payload.get("turn_id") == h.binding.turn_id]
                return
            if not cold_worker:
                assert len(h.adapter_requests) == 3
            events = await h.store.list_events(h.session_id)
            assert len([item for item in events if item.type == "turn.completed"]) == 2
            replay = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "approval-pause-continue"})
            replay_id = replay.json().get("task_id") or replay.json().get("id") or replay.json().get("task", {}).get("id")
            assert replay.status_code == 202 and replay_id == successor.id
            assert await h.store.list_events(h.session_id) == events
            if not cold_worker:
                assert len(h.adapter_requests) == 3
    finally:
        release.set()
        try:
            if execution is not None:
                await asyncio.wait_for(asyncio.shield(execution), 20)
        finally:
            if process is not None and process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 10)
            if queue is not None:
                await queue.close()
            if pause_probe is not None:
                h.runtime.unregister_pause_probe(h.session_id, pause_probe)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
