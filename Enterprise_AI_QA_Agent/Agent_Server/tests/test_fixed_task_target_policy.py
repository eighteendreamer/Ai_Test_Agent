"""Captured fixed-task inputs use the existing target policy, without requests."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from src.application.security.execution_safety_policy import ExecutionSafetyPolicy
from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.registry.tools import ToolRegistry
from tests.test_compatibility_frozen_plan import matrix_plan
from tests.test_compatibility_api_execution import api_case


def captured_fixed_browser():
    return json.loads((Path(__file__).parent / "fixtures/compatibility/native_browser_navigation_input.json")
        .read_text(encoding="utf-8"))["arguments"]


def decision(arguments, *, tool_key="browser-control", context=None):
    return ExecutionSafetyPolicy().evaluate_tool_call(tool=ToolRegistry().get(tool_key), arguments=arguments,
        active_mode_key={"browser-control": "ui_automation", "api-test-runner": "api_testing",
            "compatibility-test-runner": "compatibility_testing"}[tool_key], context=context or {})


def fixed_plan():
    task = captured_fixed_browser()["task"]
    plan = matrix_plan()
    plan.product.entrypoint = "https://example.com/unused-product"
    plan.cases = [CompatibilityCase(case_id="captured", name="Captured native task", browser_task=task,
        assertions=[row["description"] for row in task["assertions"]])]
    return plan


def _execute_plan_arguments(plan, selected_case_ids=None):
    arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json")}
    if selected_case_ids is not None:
        arguments["selected_case_ids"] = selected_case_ids
    return arguments


def test_actual_fixed_browser_input_cannot_skip_existing_private_target_admission():
    result = decision(captured_fixed_browser())
    assert result.behavior == "deny" and result.reason_code == "untrusted_private_target"


@pytest.mark.parametrize("url", ["http://169.254.169.254/", "http://metadata.google.internal/"])
@pytest.mark.parametrize("entry", ["browser", "api", "compatibility-browser", "compatibility-api"])
def test_known_blocked_targets_remain_blocked_inside_fixed_native_contracts(url, entry):
    if entry == "browser":
        arguments, tool_key = captured_fixed_browser(), "browser-control"
        arguments["task"]["target_url"] = url
    elif entry == "api":
        arguments, tool_key = {"worker_action": "execute_task", "task": api_case(url)["api_task"]}, "api-test-runner"
    else:
        plan = fixed_plan()
        if entry == "compatibility-browser":
            plan.cases[0].browser_task.target_url = url
        else:
            plan.cases = [CompatibilityCase.model_validate(api_case(url))]
        arguments, tool_key = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json")}, "compatibility-test-runner"
    result = decision(arguments, tool_key=tool_key,
        context={"trusted_resource_scope": {"project_url": url}})
    assert result.behavior == "deny" and result.reason_code == "blocked_network_target"


@pytest.mark.parametrize("form", ["list", "string", "duplicates"])
@pytest.mark.parametrize("selected", ["safe", "blocked"])
def test_compatibility_targets_follow_the_original_selected_case_semantics(form, selected):
    plan = fixed_plan()
    safe = plan.cases[0].model_copy(deep=True, update={"case_id": "safe"})
    safe.browser_task.target_url = "https://example.com/owned"
    blocked = plan.cases[0].model_copy(deep=True, update={"case_id": "blocked"})
    blocked.browser_task.target_url = "http://169.254.169.254/"
    plan.cases = [safe, blocked]
    selection = selected if form == "string" else [selected, selected] if form == "duplicates" else [selected]
    result = decision(_execute_plan_arguments(plan, selection), tool_key="compatibility-test-runner")
    assert result.behavior == ("deny" if selected == "blocked" else "allow")
    if selected == "blocked":
        assert result.reason_code == "blocked_network_target"


def test_declared_native_targets_respect_original_scope_and_do_not_scan_assertion_data():
    captured = captured_fixed_browser()
    url = captured["task"]["target_url"]
    original = deepcopy(captured)
    assert decision(captured, context={"trusted_resource_scope": {"project_url": url}}).behavior == "allow"
    captured["task"]["target_url"] = "https://example.com/owned"
    captured["task"]["assertions"][0]["expected"] = "http://169.254.169.254/"
    assert decision(captured).behavior == "allow"
    assert captured["task"]["actions"] == original["task"]["actions"]
    plan = fixed_plan()
    plan.cases[0].browser_task.target_url = "https://example.com/owned"
    plan.product.entrypoint = "http://169.254.169.254/unused"
    assert decision(_execute_plan_arguments(plan),
        tool_key="compatibility-test-runner").behavior == "allow"
    assert decision({"action": "draft_plan", "plan": fixed_plan().model_dump(mode="json")},
        tool_key="compatibility-test-runner").behavior == "allow"


def test_legacy_compatibility_execution_still_checks_its_actual_product_entrypoint():
    plan = matrix_plan()
    plan.product.entrypoint = "http://169.254.169.254/"
    result = decision({"action": "run", "plan": plan.model_dump(mode="json")}, tool_key="compatibility-test-runner")
    assert result.behavior == "deny" and result.reason_code == "blocked_network_target"
