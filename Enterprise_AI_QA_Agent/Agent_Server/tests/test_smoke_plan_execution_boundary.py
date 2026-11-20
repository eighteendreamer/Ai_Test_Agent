from __future__ import annotations

from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import pytest

from src.application.runtime.tool_input_validation import validate_tool_input
from src.application.runtime.tool_runtime_service import (
    ToolExecutionContext,
    ToolRuntimeService,
)
from src.core.config import Settings
from src.modes.smoke_testing_mode.contracts import SmokeCaseResult
from src.modes.smoke_testing_mode.contracts import SmokeCase
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from src.registry.tools import ToolRegistry
from src.schemas.tool_runtime import ModelToolCall


def _context(*, approved: bool = False, case_run_item_id: str = "") -> ToolExecutionContext:
    return ToolExecutionContext(
        session_id="smoke-plan-session",
        turn_id="smoke-plan-turn",
        trace_id="smoke-plan-trace",
        user_message="Run the reviewed smoke plan",
        normalized_input="Run the reviewed smoke plan",
        context_bundle={"run_item_id": case_run_item_id} if case_run_item_id else {},
        server_approval_granted=approved,
        trusted_case_run_item_id=case_run_item_id,
    )


async def _run(runtime, arguments, context):
    tool = ToolRegistry().get("smoke-suite-runner")
    assert validate_tool_input(tool.input_schema, arguments) == []
    return await runtime.execute(
        tool,
        ModelToolCall(id="smoke-plan-call", name=tool.key, arguments=arguments),
        context,
    )


@pytest.fixture
def smoke_runtime(monkeypatch):
    runtime = ToolRuntimeService(settings=Settings())
    smoke = runtime._smoke_testing_mode_runtime
    saved_plans = {}
    executed_urls = []

    async def initialize():
        return None

    async def resolve_project(**kwargs):
        return "reviewed-project", [], []

    async def resolve_sources(**kwargs):
        return {"warnings": [], "sources": [], "project_cases": [], "api_documents": []}

    async def save_plan_version(plan, **kwargs):
        saved_plans[plan.plan_id] = plan.model_copy(deep=True)
        return plan, []

    async def load_plan(plan_id):
        plan = saved_plans.get(plan_id)
        return (plan.model_copy(deep=True) if plan else None), []

    async def save_approved_plan(plan, **kwargs):
        return plan, []

    async def save_run_result(*, result, **kwargs):
        return result, []

    async def execute_case(case, plan, **kwargs):
        executed_urls.append(case.steps[0].api.url)
        return SmokeCaseResult(
            case_id=case.case_id,
            title=case.title,
            case_type=case.case_type,
            status="passed",
            summary="Captured at the external HTTP boundary.",
        )

    monkeypatch.setattr(smoke._plan_store, "initialize", initialize)
    monkeypatch.setattr(smoke._project_resolver, "resolve", resolve_project)
    monkeypatch.setattr(smoke._source_resolver, "resolve", resolve_sources)
    monkeypatch.setattr(smoke._plan_store, "save_plan_version", save_plan_version)
    monkeypatch.setattr(smoke._plan_store, "load_plan", load_plan)
    monkeypatch.setattr(smoke._plan_store, "save_approved_plan", save_approved_plan)
    monkeypatch.setattr(smoke._plan_store, "save_run_result", save_run_result)
    monkeypatch.setattr(smoke, "_execute_case", execute_case)
    return runtime, saved_plans, executed_urls


@pytest.mark.asyncio
async def test_model_supplied_inline_plan_cannot_replace_reviewed_smoke_plan(smoke_runtime):
    runtime, saved_plans, executed_urls = smoke_runtime
    draft = await _run(
        runtime,
        {"action": "draft_plan", "target_url": "http://127.0.0.1:8801"},
        _context(),
    )
    assert draft.output["phase"] == "awaiting_user_confirmation"
    plan = deepcopy(draft.output["plan"])
    plan_id = plan["plan_id"]
    assert saved_plans[plan_id].cases[0].steps[0].api.url == "http://127.0.0.1:8801"
    plan["target_url"] = "http://127.0.0.1:8802"
    plan["cases"][0]["steps"][0]["api"]["url"] = "http://127.0.0.1:8802"

    result = await _run(
        runtime,
        {
            "action": "execute_approved_plan",
            "plan_id": plan_id,
            "plan_version": draft.output["plan_version"],
            "plan": plan,
            "selected_case_ids": [plan["cases"][0]["case_id"]],
        },
        _context(approved=True),
    )

    assert result.status == "failed"
    assert result.output["error"] == "inline_plan_not_allowed"
    assert executed_urls == []


@pytest.mark.asyncio
async def test_reviewed_smoke_plan_executes_only_at_approved_version(smoke_runtime):
    runtime, _saved_plans, executed_urls = smoke_runtime
    draft = await _run(
        runtime,
        {"action": "draft_plan", "target_url": "http://127.0.0.1:8801"},
        _context(),
    )
    plan_id = draft.output["plan_id"]
    case_id = draft.output["plan"]["cases"][0]["case_id"]
    arguments = {
        "action": "execute_approved_plan",
        "plan_id": plan_id,
        "plan_version": draft.output["plan_version"],
        "selected_case_ids": [case_id],
    }

    without_approval = await _run(runtime, arguments, _context())
    wrong_version = await _run(
        runtime,
        {**arguments, "plan_version": arguments["plan_version"] + 1},
        _context(approved=True),
    )
    valid = await _run(runtime, arguments, _context(approved=True))

    assert without_approval.output["error"] == "approval_required"
    assert wrong_version.output["error"] == "plan_version_mismatch"
    assert valid.output["plan_id"] == plan_id
    assert executed_urls == ["http://127.0.0.1:8801"]


@pytest.mark.asyncio
async def test_smoke_run_waits_when_approved_plan_cannot_be_frozen(smoke_runtime, monkeypatch):
    runtime, _saved_plans, executed_urls = smoke_runtime
    draft = await _run(
        runtime,
        {"action": "draft_plan", "target_url": "http://127.0.0.1:8801"},
        _context(),
    )
    smoke = runtime._smoke_testing_mode_runtime

    async def fail_freeze(plan, **kwargs):
        return plan, ["fixture storage unavailable"]

    monkeypatch.setattr(smoke._plan_store, "save_approved_plan", fail_freeze)
    result = await _run(
        runtime,
        {
            "action": "execute_approved_plan",
            "plan_id": draft.output["plan_id"],
            "plan_version": draft.output["plan_version"],
        },
        _context(approved=True),
    )

    assert result.status == "failed"
    assert result.output["error"] == "plan_freeze_failed"
    assert executed_urls == []


@pytest.mark.asyncio
async def test_trusted_case_run_keeps_versioned_inline_plan_path(smoke_runtime):
    runtime, _saved_plans, executed_urls = smoke_runtime
    draft = await _run(
        runtime,
        {"action": "draft_plan", "target_url": "http://127.0.0.1:8801"},
        _context(),
    )
    plan = deepcopy(draft.output["plan"])
    result = await _run(
        runtime,
        {
            "action": "execute_approved_plan",
            "plan": plan,
            "selected_case_ids": [plan["cases"][0]["case_id"]],
        },
        _context(case_run_item_id="frozen-item-1"),
    )

    assert result.status == "completed", result.output
    assert result.output["plan_id"] == plan["plan_id"]
    assert executed_urls == ["http://127.0.0.1:8801"]


@pytest.mark.asyncio
async def test_selected_approval_blocked_case_is_preserved_in_run_result(smoke_runtime, monkeypatch):
    runtime, saved_plans, _executed_urls = smoke_runtime
    draft = await _run(
        runtime,
        {"action": "draft_plan", "target_url": "http://127.0.0.1:8801"},
        _context(),
    )
    plan_id = draft.output["plan_id"]
    saved_plans[plan_id].cases = [
        SmokeCase(
            title="写操作需要审批",
            case_type="api",
            selected=True,
            execution_eligible=False,
            requires_approval=True,
        )
    ]
    smoke = runtime._smoke_testing_mode_runtime
    monkeypatch.setattr(
        smoke,
        "_execute_case",
        SmokeTestingModeRuntime._execute_case.__get__(smoke, SmokeTestingModeRuntime),
    )

    result = await _run(
        runtime,
        {
            "action": "execute_approved_plan",
            "plan_id": plan_id,
            "plan_version": draft.output["plan_version"],
        },
        _context(approved=True),
    )

    assert result.status == "failed"
    run_result = result.output["run_result"]
    assert run_result["selected_case_count"] == 1
    assert run_result["blocked_cases"] == 1
    assert run_result["case_results"][0]["status"] == "blocked"


@pytest.mark.asyncio
@pytest.mark.parametrize("ui_execution_eligible", [True, False], ids=["eligible", "selected-ineligible"])
async def test_smoke_runtime_executes_loopback_api_and_ui_cases_with_evidence(tmp_path, ui_execution_eligible):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = b"<html><body><h1>Smoke target</h1></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    target_url = f"http://127.0.0.1:{server.server_port}/"
    try:
        runtime = SmokeTestingModeRuntime()
        context = SimpleNamespace(
            session_id="smoke-live-session",
            trace_id="smoke-live-trace",
            trusted_case_run_item_id="smoke-live-item",
            context_bundle={"run_item_id": "smoke-live-item"},
            server_approval_granted=False,
        )
        plan = {
            "plan_id": "smoke-live-plan",
            "version": 1,
            "title": "Loopback smoke runner",
            "objective": "验证本地 HTTP 目标",
            "project_scope": "loopback",
            "target_url": target_url,
            "status": "approved_for_execution",
            "cases": [
                {
                    "case_id": "api-case",
                    "title": "API health",
                    "case_type": "api",
                    "selected": True,
                    "execution_eligible": True,
                    "steps": [
                        {
                            "step_type": "api",
                            "title": "GET health",
                            "api": {
                                "method": "GET",
                                "url": target_url,
                                "expected_status": 200,
                            },
                            "assertions": [],
                        }
                    ],
                    "assertions": [],
                },
                {
                    "case_id": "ui-case",
                    "title": "页面可达",
                    "case_type": "ui",
                    "selected": True,
                    "execution_eligible": ui_execution_eligible,
                    "requires_approval": False,
                    "steps": [
                        {
                            "step_type": "ui",
                            "title": "打开首页",
                            "ui": {"page_url": target_url, "action": "open"},
                            "assertions": [],
                        }
                    ],
                    "assertions": [],
                },
            ],
        }

        result = await runtime.handle(
            {
                "action": "execute_approved_plan",
                "plan": plan,
                "selected_case_ids": ["api-case", "ui-case"],
            },
            context,
        )

        run_result = result["run_result"]
        assert requests == (["/", "/"] if ui_execution_eligible else ["/"])
        assert result["status"] == ("completed" if ui_execution_eligible else "partial"), result
        assert run_result["verdict"] == ("ready" if ui_execution_eligible else "partial")
        assert run_result["selected_case_count"] == 2
        assert run_result["passed_cases"] == (2 if ui_execution_eligible else 1)
        assert run_result["blocked_cases"] == (0 if ui_execution_eligible else 1)
        by_id = {case["case_id"]: case for case in run_result["case_results"]}
        assert by_id["api-case"]["status"] == "passed"
        assert by_id["ui-case"]["status"] == ("passed" if ui_execution_eligible else "blocked")
        evidence_labels = {
            evidence["label"]
            for case in run_result["case_results"]
            for evidence in case["evidence"]
        }
        assert evidence_labels == (
            {"http_response", "page_reachability"} if ui_execution_eligible else {"http_response"}
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
