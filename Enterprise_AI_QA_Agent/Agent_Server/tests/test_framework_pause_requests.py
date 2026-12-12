"""Public cooperative pause uses the existing durable task control channel."""
from __future__ import annotations

import json
from contextlib import asynccontextmanager

import httpx
import pytest
import pytest_asyncio

from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.schemas.session import ExecutionRequest, SessionSnapshot, SessionStatus
from tests.test_agent_task_dispatch import harness
from tests.test_framework_graph_input_asset import prepared_graph_input
from tests.test_framework_message_stages import selected
from tests.test_framework_model_admission import admission


def _run_pause_control_api(settings, prefix, ready_key, stop_key):
    """Reconstruct real control routes in an independent loopback process."""
    import asyncio
    import os
    import socket

    import uvicorn
    from fastapi import FastAPI
    from redis.asyncio import Redis

    from src.api.routes.sessions import router
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from tests.test_agent_task_dispatch import Runtime, build_services

    class ControlOnlyRuntime(Runtime):
        async def execute_turn(self, *args, **kwargs):
            raise AssertionError("Control API cannot execute a graph")

        async def resume_turn(self, *args, **kwargs):
            raise AssertionError("Control API cannot resume a graph")

    async def run():
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix, client=redis)
        await resources.connect()
        _store, _tasks, sessions, dispatcher = build_services(settings, ControlOnlyRuntime(), resources)
        app = FastAPI()
        app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = sessions, dispatcher, settings
        app.include_router(router)
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="off", timeout_graceful_shutdown=5))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        raise AssertionError("Control API exited before readiness")
                    await asyncio.sleep(.01)
            await redis.lpush(ready_key, json.dumps({"origin": origin, "pid": os.getpid()}))
            async with asyncio.timeout(180):
                while not await redis.exists(stop_key):
                    if serving.done():
                        await serving
                        raise AssertionError("Control API exited before stop")
                    await asyncio.sleep(.05)
        finally:
            server.should_exit = True
            await serving
            listener.close()
            await resources.close()
            await redis.aclose()

    asyncio.run(run())


@asynccontextmanager
async def native_pause_control_api(h):
    import asyncio
    import multiprocessing
    import os
    from uuid import uuid4

    from tests.framework_worker_diagnostics import native_pause_control_api_process
    from tests.test_framework_task_control import wait_gate

    suffix = uuid4().hex
    ready_key, stop_key = f"{h.prefix}:control-api-ready:{suffix}", f"{h.prefix}:control-api-stop:{suffix}"
    process = multiprocessing.get_context("spawn").Process(target=native_pause_control_api_process,
        args=(h.settings, h.prefix, ready_key, stop_key))
    process.start()
    try:
        reached = await wait_gate(h.redis, ready_key, 30, process=process)
        identity = json.loads(reached[1])
        assert identity["pid"] == process.pid != os.getpid()
        yield identity["origin"]
    finally:
        await h.redis.set(stop_key, "stop")
        await asyncio.to_thread(process.join, 15)
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
            raise AssertionError("Control API did not stop gracefully")
        assert process.exitcode == 0
        process.close()


@pytest_asyncio.fixture
async def pause_request_turn(admission):
    h = admission
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    h.task = await selected(h)
    h.stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await h.stages.begin(h.task.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list()))
    await h.stages.freeze_execution(h.task.runtime_owner, ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=h.task.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding))
    await h.stages.submit_runtime(h.task.runtime_owner)
    h.graph = prepared_graph_input(h.binding, h.task.trace_id,
        feature_flags={"framework_pause_version": 1}, initial_state={
            "session_id": h.session_id, "turn_id": h.binding.turn_id, "trace_id": h.task.trace_id,
            "selected_model_key": "primary", "context_bundle": {
                "runtime_binding": h.binding.model_dump(mode="json"), "framework_pause_version": 1},
            "event_log": [],
        })
    await h.stages.record_graph_input(h.task.runtime_owner, h.graph)
    return h


async def post_pause(h, *, reason="finish the in-flight operation"):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        return await client.post(f"/sessions/{h.session_id}/pause", json={"reason": reason, "source": "test"})


def owner_row(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {h.tasks._tasks}_runtime WHERE binding_id=%s", (h.binding.binding_id,))
        return dict(cur.fetchone())


def test_framework_pause_requests_are_an_explicit_default_closed_control():
    assert DeepAgentsConfig().model_dump().get("pause_requests_enabled") is False
    assert DeepAgentsConfig(pause_requests_enabled=True).model_dump()["pause_requests_enabled"] is True
    assert DeepAgentsConfig(pause_requests_enabled=True).model_dump().get("subagent_pause_enabled") is False
    assert DeepAgentsConfig(subagent_pause_enabled=True).model_dump()["subagent_pause_enabled"] is True


@pytest.mark.asyncio
async def test_http_pause_persists_one_intent_without_revoking_running_owner(pause_request_turn):
    h = pause_request_turn
    owner = owner_row(h)
    stage = h.stages.get(h.task.id, h.session_id)
    response = await post_pause(h)
    assert response.status_code == 200, response.text
    assert response.json()["control_state"] == "pause_requested"
    assert response.json()["is_interrupted"] is False
    assert response.json()["is_resumable"] is False
    saved = await h.tasks.get(h.task.id)
    assert saved.status == "running" and saved.pause_requested
    assert owner_row(h) == owner
    assert h.stages.get(h.task.id, h.session_id) == stage
    # A separately reconstructed reader sees the persisted signal. No local
    # Runtime registry or process-local fallback supplies it.
    assert await PostgresAgentTaskStore(h.settings, h.store).pause_request(h.task.id) == (
        True, "finish the in-flight operation")
    events = await h.store.list_events(h.session_id)
    intent, = [event for event in events if event.type == "runtime.pause_requested"]
    assert intent.payload["binding_id"] == h.binding.binding_id
    assert intent.payload["owner_revoked"] is False
    assert (await post_pause(h, reason="repeat must retain original intent")).status_code == 200
    assert await h.store.list_events(h.session_id) == events
    assert owner_row(h) == owner


@pytest.mark.asyncio
async def test_resume_routing_context_is_readonly_and_cannot_replace_native_admission(pause_request_turn):
    """A server binding routes to v2; it cannot bless an incomplete checkpoint."""
    from datetime import datetime, timezone

    h = pause_request_turn
    snapshot = SessionSnapshot(id="routing-only-pause", session_id=h.session_id, version=1,
        stage="paused", created_at=datetime.now(timezone.utc), graph_state={
            "turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")}})
    await h.store.save_snapshot(h.session_id, snapshot)
    await h.tasks.finish(h.task, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(h.session_id, status=SessionStatus.paused,
        mutate=lambda metadata, _status: metadata)
    owner, events = owner_row(h), await h.store.list_events(h.session_id)
    tasks = await h.tasks.list_session(h.session_id)
    binding, predecessor = await h.tasks.get_framework_pause_resume_context(h.session_id, snapshot.id)
    assert binding == h.binding and predecessor.id == h.task.id
    assert predecessor.trace_id == h.task.trace_id
    assert not hasattr(predecessor, "lease_token")
    assert owner_row(h) == owner
    assert await h.store.list_events(h.session_id) == events
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        response = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "no-native-proof"})
    assert response.status_code == 409, response.text
    assert await h.tasks.list_session(h.session_id) == tasks
    assert await h.store.list_events(h.session_id) == events
    assert owner_row(h) == owner


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["disabled", "old_graph", "missing_graph", "corrupt_stage", "expired_owner", "queued_input"])
async def test_ineligible_framework_pause_does_not_change_owner_or_control(pause_request_turn, changed):
    h = pause_request_turn
    if changed == "disabled":
        h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": False})
    elif changed == "queued_input":
        await h.store.update_status_and_mutate_metadata(h.session_id, status=None,
            mutate=lambda metadata, _status: metadata.update(pending_input_queue=[{"id": "another-input"}]))
    else:
        from src.schemas.framework_approval import approval_value_hash

        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if changed == "expired_owner":
                cur.execute(f"UPDATE {h.tasks._tasks}_runtime SET expires_at=clock_timestamp()-interval '1 second' "
                    "WHERE binding_id=%s", (h.binding.binding_id,))
            else:
                stage = h.stages.get(h.task.id, h.session_id).model_dump(mode="json")
                if changed == "missing_graph":
                    stage["source_manifest"].pop("graph_input_asset")
                elif changed == "old_graph":
                    graph = stage["source_manifest"]["graph_input_asset"]
                    graph["feature_flags"].pop("framework_pause_version")
                    graph["runtime_preparation"]["initial_state"]["context_bundle"].pop("framework_pause_version")
                    graph["asset_sha256"] = approval_value_hash({k: v for k, v in graph.items() if k != "asset_sha256"})
                stage["source_sha256"] = ("0" * 64 if changed == "corrupt_stage"
                    else approval_value_hash(stage["source_manifest"]))
                cur.execute(f"UPDATE {h.stages._table} SET record=%s::jsonb WHERE task_id=%s",
                    (json.dumps(stage), h.task.id))
    owner = owner_row(h)
    before = await h.tasks.get(h.task.id)
    session = await h.store.get_session(h.session_id)
    events = await h.store.list_events(h.session_id)
    response = await post_pause(h)
    assert response.status_code == 409, response.text
    assert await h.tasks.get(h.task.id) == before
    assert await h.store.get_session(h.session_id) == session
    assert await h.store.list_events(h.session_id) == events
    assert owner_row(h) == owner
