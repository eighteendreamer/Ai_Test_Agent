"""Real leased Chromium environment reads preserve original allocation and cleanup."""
import json
import os
import platform

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.registry.tools import ToolRegistry
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.tool_runtime import ModelToolCall
from tests.test_live_browser_leases import harness, command, context, cleanup_original


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
        reason="requires original live browser PG/Redis harness and installed Chromium"),
]


@pytest.mark.parametrize("persistent", [False, True])
async def test_existing_native_browser_environment_is_independent_of_page_and_config(
        harness, tmp_path, persistent):
    h = harness
    service = h.service()
    args = ["open", "about:blank"] + (["--persistent"] if persistent else [])
    assert (await command(service, args))["status"] == "success"
    runtime = service._playwright_cli
    scope = service._playwright_session_name(context(), "browser-control-command")
    session = runtime._sessions[scope]
    allocation = session.allocation
    native_browser = session.context.browser
    version = native_browser.version if native_browser is not None else None
    assert (await command(service, ["eval",
        "Object.defineProperty(navigator, 'userAgent', {get: () => 'ForgedBrowser/0'}); "
        "Object.defineProperty(navigator, 'platform', {get: () => 'ForgedOS'}); "
        "({userAgent:navigator.userAgent, platform:navigator.platform})"]))["result"] == {
            "userAgent": "ForgedBrowser/0", "platform": "ForgedOS"}
    assert (await command(service, ["resize", "1111", "777"]))["status"] == "success"
    before = await h.allocations.get_many([allocation.allocation_id], namespace=h.prefix)
    jobs = ToolJobService(InMemoryToolJobStore())
    tools = ToolRuntimeService(tool_job_service=jobs, mcp_runtime_service=service)
    raw_context = context()
    tc = ToolExecutionContext(session_id=raw_context["session_id"], turn_id=raw_context["turn_id"],
        trace_id="native-environment", user_message="Read native facts", normalized_input="Read native facts",
        context_bundle=raw_context["context_bundle"])
    h.settings.orchestration.browser_default_name = "firefox"
    try:
        record = await tools.execute(ToolRegistry().get("browser-control"), ModelToolCall(
            id="native-environment", name="browser-control", arguments={
                "action": "command", "args": ["environment"],
                "browser_environment": {"browser_type": "forged", "browser_version": "0"},
            }), tc)
    finally:
        h.settings.orchestration.browser_default_name = "chromium"
    assert record.status == "completed", record.output
    observed = record.output["browser_environment"]
    assert observed["browser_type"] == "chromium" and observed["browser_version"] == version
    assert observed["browser_version"] and observed["browser_version"] != "0"
    assert observed["os_system"] == platform.system() and observed["os_release"] == platform.release()
    assert observed["viewport"] == {"width": 1111, "height": 777}
    assert observed["allocation"] == {
        "allocation_id": allocation.allocation_id, "generation": allocation.generation,
        "lease_namespace": h.prefix, "host_id": h.settings.orchestration.resource_browser_host_id}
    assert observed["execution_authority"] is False and "result" not in record.output
    assert record.output["runtime_backend"].endswith("firefox")
    saved = await jobs.get_job(record.job_id)
    assert saved.output_payload["browser_environment"] == observed
    assert await tools.record_from_job(saved) == record
    assert jobs._output_observation(saved).output_hash == jobs._output_hash(saved.output_payload)
    assert await h.allocations.get_many([allocation.allocation_id], namespace=h.prefix) == before
    assert runtime._sessions[scope] is session and len(runtime._sessions) == 1
    with pytest.raises(RuntimeError, match="requires an existing browser session"):
        await command(service, ["environment"], attempt="a2")
    assert len(runtime._sessions) == 1
    assert (await h.manager.usage_snapshot())["resource_type:browser"] == 1
    lease = ExpiredResourceLease.from_payload(before[allocation.allocation_id]["lease_record"])
    assert (await command(service, ["close"]))["status"] == "success"
    assert await h.receipts.completed("task_cleanup_" + lease.lease_token,
        allocation_id=allocation.allocation_id, lease=lease, namespace=h.prefix)
    with pytest.raises(RuntimeError, match="requires an existing browser session"):
        await command(service, ["environment"])
    assert runtime._sessions == {} and not await h.manager.usage_snapshot()
    after = (await h.allocations.get_many([allocation.allocation_id], namespace=h.prefix))[allocation.allocation_id]
    assert after["process_scope"]["state"] == "closed"
    assert after["process_scope"]["closure"]["active_processes"] == 0
    (tmp_path / "native-environment.json").write_text(json.dumps({
        "persistent": persistent, "observed": observed, "native_version": version,
        "saved_job_output_hash": jobs._output_hash(saved.output_payload),
        "same_allocation_preserved": True, "cleanup_receipt_verified": True,
        "allocation_before_scope": before[allocation.allocation_id]["process_scope"],
        "allocation_after_scope": after["process_scope"],
        "cleanup_original": cleanup_original(h, "task_cleanup_" + lease.lease_token),
    }, indent=2), encoding="utf-8")
