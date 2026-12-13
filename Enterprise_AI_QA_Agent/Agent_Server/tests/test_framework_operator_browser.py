"""Shipped workbench controls for the original approval and its durable outcome.

No mocked browser responses, injected Pinia state or replacement adjudication.
The model remains controlled; PG/Redis, target HTTP, Worker kill and UI/API are real.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import socket
from urllib.parse import parse_qs, urlparse
from uuid import uuid4

import httpx
import pytest
import uvicorn
from playwright.async_api import async_playwright, expect

from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_pause_lifecycle import paused_application_material
from tests import test_framework_unsealed_result_reconstruction as original

ROOT = Path(__file__).resolve().parents[2]
WEB = ROOT / "agent_web"
pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_OPERATOR_BROWSER") != "1",
    reason="requires authorized loopback PG/Redis/MySQL, installed Chromium and local frontend dependencies")


class EndStreamAtCursor:
    """Send the original last paused frame intact, then end this HTTP response."""

    def __init__(self, app, *, path, cursor):
        self.app = app
        self.path = path
        self.prefix = f"id: {cursor}\n".encode()

    async def __call__(self, scope, receive, send):
        if scope.get("path") != self.path:
            return await self.app(scope, receive, send)

        async def end_at_cursor(message):
            if message["type"] == "http.response.body" and message.get("body", b"").startswith(self.prefix):
                message = {**message, "more_body": False}
            await send(message)

        await self.app(scope, receive, end_at_cursor)


@asynccontextmanager
async def browser_application(app, h, directory, *, api_token="fixture-shared-access"):
    from src.api.routes import auth, health, registry, settings as settings_routes
    from src.application.registries.registry_service import RegistryService
    from src.application.settings.settings_service import SettingsService
    from src.application.settings.workspace_settings_service import WorkspaceSettingsService
    from src.infrastructure.application_config_store import MySQLApplicationConfigStore
    from src.infrastructure.channel_config_store import MySQLChannelConfigStore
    from src.infrastructure.email_config_store import MySQLEmailConfigStore
    from src.infrastructure.model_config_store import MySQLModelConfigStore
    from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
    from src.registry.agents import AgentRegistry
    from src.registry.models import ModelRegistry
    from src.registry.modes import ModeRegistry
    from src.registry.skills import SkillRegistry
    from src.registry.mcp import MCPRegistry

    settings = h.settings.model_copy(deep=True)
    table = "qa_operator_ui_" + uuid4().hex
    settings.database.application_config_table = table
    store = MySQLApplicationConfigStore(settings)
    workspace = WorkspaceSettingsService(store, legacy_dir=directory)
    models = MySQLModelConfigStore(settings)
    app.state.settings = settings
    app.state.tool_job_service = h.jobs
    app.state.registry_service = RegistryService(AgentRegistry(), h.registry, ModelRegistry(models),
        SkillRegistry(directory / "empty-skills"), MCPRegistry(), ModeRegistry())
    app.state.settings_service = SettingsService(settings, models, MySQLEmailConfigStore(settings),
        MySQLChannelConfigStore(settings), workspace)
    for router in (auth.router, health.router, registry.router, settings_routes.router):
        app.include_router(router, prefix="/api/v1")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    api_origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False,
        timeout_graceful_shutdown=5))
    serving = None
    frontend = None
    created = False
    try:
        with mysql_raw_connection(settings) as connection, connection.cursor() as cursor:
            cursor.execute("SHOW TABLES LIKE %s", (table,))
            assert cursor.fetchone() is None
        workspace.initialize()
        created = True
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        async with asyncio.timeout(15):
            while not server.started:
                if serving.done(): await serving
                await asyncio.sleep(.01)
        with socket.socket() as reservation:
            reservation.bind(("127.0.0.1", 0))
            port = reservation.getsockname()[1]
        origin = f"http://127.0.0.1:{port}"
        node = os.environ["QA_OPERATOR_UI_NODE"]
        command = [node, str(WEB / "node_modules/vite/bin/vite.js"), "--host", "127.0.0.1", "--port", str(port)]
        with (directory / "vite.stdout").open("wb") as out, (directory / "vite.stderr").open("wb") as err:
            frontend = await asyncio.create_subprocess_exec(*command, cwd=WEB,
                env={**os.environ, "VITE_API_PROXY_TARGET": api_origin, "API_AUTH_TOKEN": api_token},
                stdout=out, stderr=err)
            async with httpx.AsyncClient() as client, asyncio.timeout(30):
                while True:
                    if frontend.returncode is not None:
                        raise AssertionError("Frontend exited; see preserved Vite stdout/stderr")
                    try:
                        if (await client.get(origin)).status_code == 200: break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(.1)
            yield origin
    finally:
        if frontend is not None and frontend.returncode is None:
            frontend.terminate()
            await asyncio.wait_for(frontend.wait(), 15)
        if serving is not None:
            server.should_exit = True
            await asyncio.wait_for(serving, 15)
        listener.close()
        if created:
            with mysql_raw_connection(settings) as connection, connection.cursor() as cursor:
                cursor.execute(f"DROP TABLE `{table}`")


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
@pytest.mark.parametrize("disconnect", [False, True], ids=["continuous", "reconnect"])
async def test_workbench_resumes_before_deciding_paused_sibling(paused_application_material, tmp_path, disconnect):
    from fastapi import FastAPI
    from src.api.api_auth_middleware import APIAuthenticationMiddleware
    from src.api.routes.sessions import router
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from tests.test_framework_approval_continuation import receipt
    from tests.test_framework_approval_recovery import run_delivery

    h = paused_application_material
    await h.tasks.finish(h.pause_producer, status="paused", result_status="paused")
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    before = await h.store.get_latest_snapshot(h.session_id)
    sibling = h.proposals["B"].approval.id
    assert before.graph_state["pending_turn"]["pending_approval_ids"] == [sibling]
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.session_service = h.sessions
    app.state.agent_task_dispatcher = h.dispatcher
    access = uuid4().hex
    app.add_middleware(APIAuthenticationMiddleware, api_token=access, api_v1_prefix="/api/v1", app_env="test")
    session_path = f"/api/v1/sessions/{h.session_id}"
    resume_path = f"{session_path}/resume"
    decision_path = f"{session_path}/approvals/{sibling}"
    posts, errors, streams = [], [], []
    stream_path = f"{session_path}/events"
    cursors, frames = [], []
    reconnecting, release = asyncio.Event(), asyncio.Event()
    initial = await h.store.list_events(h.session_id, limit=None)
    cursor = initial[-1].id
    if disconnect:
        app.add_middleware(EndStreamAtCursor, path=stream_path, cursor=cursor)
    async with browser_application(app, h, tmp_path, api_token=access) as origin, async_playwright() as playwright:
        browser = await playwright.chromium.launch()
        try:
            context = await browser.new_context(service_workers="block", viewport={"width": 1440, "height": 1000})

            async def restrict(route):
                url = urlparse(route.request.url)
                if url.scheme in {"http", "https"} and url.netloc != urlparse(origin).netloc:
                    errors.append("unexpected origin")
                    await route.abort()
                    return
                if route.request.method == "POST":
                    posts.append(url.path)
                if url.path == stream_path:
                    cursors.append(parse_qs(url.query).get("last_event_id", []))
                    if disconnect and len(cursors) == 2:
                        reconnecting.set()
                        await release.wait()
                await route.continue_()

            await context.route("**/*", restrict)
            page = await context.new_page()
            network = await context.new_cdp_session(page)
            network.on("Network.eventSourceMessageReceived",
                lambda event: frames.append((event["requestId"], event["eventId"])))
            await network.send("Network.enable")
            page.on("pageerror", lambda error: errors.append(type(error).__name__))
            page.on("response", lambda response: streams.append(response.status)
                if urlparse(response.url).path == stream_path else None)
            await page.goto(f"{origin}/home?session_id={h.session_id}")
            status = page.locator(".runtime-status-square-label")
            card = page.locator(".approval-sidecard")
            resume = page.locator("button.runtime-action-btn")
            await expect(card).to_be_visible(timeout=30000)
            await expect(status).to_have_text("已暂停")
            await expect(card.locator("button:disabled")).to_have_count(2)
            await expect(card).to_contain_text("会话恢复后再审批")
            if disconnect:
                await asyncio.wait_for(reconnecting.wait(), 10)
                assert cursors == [[], [cursor]]
                assert [event_id for _, event_id in frames] == [item.id for item in initial]
            async with page.expect_response(lambda r: urlparse(r.url).path == resume_path
                    and r.request.method == "POST") as resumed:
                await resume.click()
            response = await resumed.value
            assert response.status == 202
            queued = await response.json()
            assert queued["task"]["operation"] == "manual_resume"
            assert [item["id"] for item in queued["session"]["pending_approvals"]] == [sibling]
            await expect(resume).to_have_count(0)
            await expect(card.locator("button:disabled")).to_have_count(2)
            assert posts == [resume_path] and receipt(h, "B") is None
            await run_delivery(h, queued["task"]["id"])
            if disconnect:
                assert len(frames) == len(initial) and streams == [200]
                release.set()
            await expect(status).to_have_text("待审批", timeout=15000)
            await expect(card.locator("button:enabled")).to_have_count(2)
            after = await h.store.get_latest_snapshot(h.session_id)
            assert after.graph_state["framework_messages"] == before.graph_state["framework_messages"]
            assert receipt(h, "B") is None and posts == [resume_path]
            async with page.expect_response(lambda r: urlparse(r.url).path == decision_path
                    and r.request.method == "POST") as decided:
                await card.locator("button.secondary-btn").click()
            response = await decided.value
            assert response.status == 202 and response.request.post_data_json["decision"] == "denied"
            decision = await response.json()
            assert decision["task"]["reference_id"] == sibling
            await run_delivery(h, decision["task"]["id"])
            await expect(status).to_have_text("已完成", timeout=15000)
            await expect(card).to_have_count(0)
            assert receipt(h, "B").applied_at is not None
            assert [value for value, _ in h.effects] == ["A"]
            assert posts == [resume_path, decision_path]
            persisted = await h.store.list_events(h.session_id, limit=None)
            assert [item.type for item in persisted[len(initial):]].count("runtime.resume_queued") == 1
            async with asyncio.timeout(10):
                while len(frames) < len(persisted):
                    await asyncio.sleep(.02)
            assert [event_id for _, event_id in frames] == [item.id for item in persisted]
            assert cursors == ([[], [cursor]] if disconnect else [[]])
            assert streams == [200] * len(cursors)
            assert len({request_id for request_id, _ in frames}) == len(cursors)
            assert not errors
        finally:
            release.set()
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [{"tool_key": "api-test-runner", "api_runner_target": True,
    "api_runner_unknown_write": True}], indirect=True)
async def test_original_lost_post_is_adjudicated_in_the_workbench(prepared_approval_runtime, caplog, monkeypatch, tmp_path):
    h = prepared_approval_runtime
    adjudicate = original.adjudicate_lost_write_response
    audits = []

    async def submit(app, token, readonly_token, config, payload, url):
        requests = []
        responses = []
        errors = []
        unexpected = []
        async with browser_application(app, h, tmp_path) as origin, async_playwright() as playwright:
            browser = await playwright.chromium.launch()
            context = await browser.new_context(service_workers="block", viewport={"width": 1440, "height": 1000})
            try:
                async def restrict(route):
                    parsed = urlparse(route.request.url)
                    if parsed.scheme in {"http", "https"} and parsed.hostname not in {"127.0.0.1", "localhost"}:
                        unexpected.append(parsed.hostname)
                        await route.abort()
                    else:
                        await route.continue_()
                await context.route("**/*", restrict)
                page = await context.new_page()
                page.on("pageerror", lambda error: errors.append(str(error)))
                page.on("request", lambda request: requests.append({"path": urlparse(request.url).path,
                    "method": request.method}) if "/api/v1/" in request.url else None)
                page.on("response", lambda response: responses.append({"path": urlparse(response.url).path,
                    "status": response.status}) if "/api/v1/" in response.url else None)
                await page.goto(f"{origin}/home?session_id={h.session_id}")
                form = page.locator("form.approval-effect-adjudication-form")
                await expect(form).to_be_visible(timeout=30000)
                for width in (1440, 1024, 768):
                    await page.set_viewport_size({"width": width, "height": 1000})
                    await page.wait_for_function("""() => { const panel = document.querySelector('.approval-panel');
                        if (!panel) return false; const box = panel.getBoundingClientRect();
                        return box.left >= 0 && box.right <= window.innerWidth; }""", timeout=3000)
                    bounds = await page.locator(".approval-panel").bounding_box()
                    assert bounds is not None and bounds["x"] >= 0 and bounds["x"] + bounds["width"] <= width, {
                        "viewport_width": width, "approval_panel": bounds}
                await page.set_viewport_size({"width": 1440, "height": 1000})
                await expect(form.locator('select[name="adjudicationObservation"]')).to_have_value(payload["observer_tool_job_id"])
                await expect(form.locator('button[name="submitEffectAdjudication"]')).to_be_disabled()
                # The proxy must preserve even rejected personal credentials.
                await form.locator('input[name="personalCredential"]').fill(token + "invalid")
                await form.locator('button[name="verifyOperator"]').click()
                await expect(form.locator('[role="alert"]')).to_be_visible()
                await expect(form.locator('input[name="personalCredential"]')).to_have_value("")
                await form.locator('input[name="personalCredential"]').fill(readonly_token)
                await form.locator('button[name="verifyOperator"]').click()
                await expect(form).to_contain_text("未授予人工裁决权限")
                await expect(form.locator('button[name="submitEffectAdjudication"]')).to_be_disabled()
                await form.locator('input[name="personalCredential"]').fill(token)
                await form.locator('button[name="verifyOperator"]').click()
                await expect(form).to_contain_text(config["subject"])
                await form.locator('select[name="effectOutcome"]').select_option(payload["effect_outcome"])
                await form.locator('textarea[name="adjudicationNote"]').fill(payload["note"])
                await expect(form.locator('button[name="submitEffectAdjudication"]')).to_be_disabled()
                await form.locator('input[name="acknowledgeLostResponse"]').check()
                await expect(form.locator('button[name="submitEffectAdjudication"]')).to_be_enabled()
                await page.screenshot(path=str(tmp_path / "before-adjudication.png"), full_page=True,
                    mask=[form.locator('input[name="personalCredential"]')])
                async with page.expect_response(lambda response: urlparse(response.url).path == url
                    and response.request.method == "POST") as sending:
                    await form.locator('button[name="submitEffectAdjudication"]').click()
                response = await sending.value
                assert response.status == 200
                audit = await response.json()
                await expect(page.locator(".approval-effect-adjudication")).to_contain_text(audit["id"])
                await expect(page.locator(".approval-effect-observation")).to_contain_text("非权威")
                await expect(page.locator(".approval-effect-observation")).not_to_contain_text("尚未完成对账")
                assert len([r for r in requests if r == {"method": "POST", "path": url}]) == 1
                assert not [r for r in requests if r == {"method": "POST", "path": "/api/v1/sessions"}]
                assert not await page.locator('input[name="personalCredential"]').count() or (
                    await page.locator('input[name="personalCredential"]').input_value() == "")
                storage = await page.evaluate("JSON.stringify([Object.entries(localStorage), Object.entries(sessionStorage)])")
                assert all(secret not in storage for secret in (token, readonly_token))
                assert not errors and not unexpected, {"page_errors": errors, "unexpected_hosts": unexpected}
                await page.screenshot(path=str(tmp_path / "after-adjudication.png"), full_page=True)
                (tmp_path / "browser-adjudication.json").write_text(json.dumps({"session_id": h.session_id,
                    "audit": audit, "requests": requests, "responses": responses, "page_errors": errors,
                    "unexpected_hosts": unexpected, "credential_persisted": False,
                    "source_sha256": {name: hashlib.sha256((WEB / name).read_bytes()).hexdigest() for name in (
                        "src/main.ts", "src/App.vue", "src/stores/session.ts", "src/styles.css",
                        "src/components/chat/ApprovalPanel.vue", "src/components/chat/ApprovalEffectAdjudication.vue")},
                    "scope": "real workbench/HTTP/auth/PG adjudication; ephemeral server-configured test principals, controlled model"},
                    ensure_ascii=False, indent=2), encoding="utf-8")
                audits.append(audit)
                return audit
            finally:
                await context.close()
                await browser.close()

    async def through_browser(*args):
        return await adjudicate(*args, browser_submit=submit)

    monkeypatch.setattr(original, "adjudicate_lost_write_response", through_browser)
    await original.test_unknown_api_runner_write_effect_is_not_replayed_after_approval_worker_kill(h, caplog, monkeypatch)
    assert len(audits) == 1
