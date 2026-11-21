"""Frozen browser tasks reuse the native browser workflow, with explicit criteria."""
from copy import deepcopy

import pytest
from pydantic import ValidationError

from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.modes.compatibility_testing_mode.runner_dispatcher import CompatibilityRunnerDispatcher
from tests.test_compatibility_api_execution import api_case
from tests.test_compatibility_frozen_plan import matrix_plan
from tests.test_compatibility_frozen_plan import compatibility_case, execution_context, formal_harness, reviewed_domain, harness
from tests.test_compatibility_runner_persistence import settings_for
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.modes.compatibility_testing_mode.runtime import CompatibilityTestingModeRuntime
from src.registry.tools import ToolRegistry
import os


def browser_case(url="http://127.0.0.1:1/", case_id="launch"):
    return {"case_id": case_id, "name": "Click and read the actual counter",
        "assertions": ["Counter is one"], "browser_task": {
            "task_id": case_id, "target_url": url,
            "actions": [{"type": "click", "selector": "#run"}],
            "assertions": [{"description": "Counter is one", "javascript":
                "Number(document.querySelector('#count').textContent)", "operator": "equals", "expected": 1}],
        }}


def browser_plan(url="http://127.0.0.1:1/"):
    plan = matrix_plan()
    for environment in plan.environments:
        environment.browser = "chromium"
        environment.viewport = "1111x777"
    plan.cases = [CompatibilityCase.model_validate(browser_case(url, key)) for key in ("launch", "navigation")]
    return plan


def test_browser_cases_generate_exact_native_execution_for_every_selected_cell():
    plan = browser_plan()
    before = plan.model_dump(mode="json")
    dispatch = CompatibilityRunnerDispatcher().build_dispatch_plan(plan=plan)
    assert dispatch.total_case_runs == 4
    for task in dispatch.tasks:
        assert len(task.mode_calls) == 2
        for case, call in zip(plan.cases, task.mode_calls, strict=True):
            assert call.tool_key == "browser-control"
            assert call.arguments == {"action": "execute_task", "task": case.browser_task.model_dump(mode="json"),
                "launch": {"browser": "chromium", "viewport": {"width": 1111, "height": 777}},
                "compatibility_environment": task.metadata["environment"], "compatibility_case_ids": [case.case_id]}
        assert task.metadata["cases"] == before["cases"]
    assert plan.model_dump(mode="json") == before


@pytest.mark.parametrize("field,value", [
    ("status", "passed"), ("check_results", [{"passed": True}]), ("execution_checkpoint", {}),
    ("browser_environment", {"browser_type": "chromium"}), ("response_body", {"count": 1}),
    ("worker_session_id", "other"), ("unknown_field", True),
])
def test_static_browser_input_rejects_runtime_results_and_unknown_fields(field, value):
    row = browser_case()
    row["browser_task"][field] = value
    with pytest.raises(ValidationError, match="extra_forbidden"):
        CompatibilityCase.model_validate(row)


@pytest.mark.parametrize("fault", [
    "no-assertion", "missing-description", "different-description", "extra-text", "steps",
    "unsupported-action", "missing-selector", "no-url", "no-javascript", "semantic",
])
def test_browser_case_maps_every_requirement_to_executable_native_assertions(fault):
    row = browser_case()
    task = row["browser_task"]
    if fault == "no-assertion":
        task["assertions"] = []
    elif fault == "missing-description":
        task["assertions"][0].pop("description")
    elif fault == "different-description":
        task["assertions"][0]["description"] = "different"
    elif fault == "extra-text":
        row["assertions"].append("Not executed")
    elif fault == "steps":
        row["steps"] = [{"action": "open", "target": "/not-executed"}]
    elif fault == "unsupported-action":
        task["actions"][0]["type"] = "unknown"
    elif fault == "missing-selector":
        task["actions"][0].pop("selector")
    elif fault == "no-url":
        task["target_url"] = ""
    elif fault == "no-javascript":
        task["assertions"][0]["javascript"] = ""
    elif fault == "semantic":
        task["assertions"][0]["operator"] = "semantic"
    with pytest.raises(ValidationError):
        CompatibilityCase.model_validate(row)


def test_legacy_and_mixed_api_browser_requirements_keep_all_native_calls():
    plan = matrix_plan()
    original = plan.model_dump(mode="json")
    assert all("browser_task" not in row for row in original["cases"])
    native_browser = browser_case(case_id="browser")
    mixed = api_case(case_id="mixed")
    mixed["browser_task"] = deepcopy(native_browser["browser_task"])
    mixed["browser_task"]["task_id"] = "mixed"
    mixed["assertions"] += native_browser["assertions"]
    plan.environments = plan.environments[:1]
    plan.environments[0].browser = "chromium"
    plan.cases = [plan.cases[0], CompatibilityCase.model_validate(native_browser), CompatibilityCase.model_validate(mixed)]
    [task] = CompatibilityRunnerDispatcher().build_dispatch_plan(plan=plan).tasks
    assert [call.tool_key for call in task.mode_calls] == [
        "smoke-suite-runner", "ui-automation-runner", "api-test-runner",
        "browser-control", "api-test-runner", "browser-control"]
    assert task.mode_calls[-2].arguments["task"]["task_id"] == "mixed"
    assert task.mode_calls[-1].arguments["task"]["task_id"] == "mixed"


def test_registry_publishes_resolvable_fixed_task_and_launch_schemas():
    from jsonschema import Draft202012Validator

    descriptor = ToolRegistry().get("browser-control")
    schema = descriptor.input_schema
    assert "execute_task" in schema["properties"]["action"]["description"]
    value = {"action": "execute_task", "task": browser_case()["browser_task"],
        "launch": {"browser": "chromium", "viewport": {"width": 1111, "height": 777}}}
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema).validate(value)
    assert "task" in schema["properties"] and "launch" in schema["properties"]
    for field in ("task_result", "worker_kind"):
        assert field in descriptor.output_schema
    value["task"]["assertions"] = []
    assert not Draft202012Validator(schema).is_valid(value)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires original reviewed versions, frozen suites and claimed RunItems")
@pytest.mark.parametrize("drift", ["none", "url", "action", "assertion", "browser", "viewport"])
async def test_reviewed_browser_inputs_remain_frozen_before_enqueue(formal_harness, tmp_path, drift):
    plan = browser_plan()
    async with compatibility_case(formal_harness, plan) as formal:
        changed = plan.model_copy(deep=True)
        if drift == "url":
            changed.cases[0].browser_task.target_url = "http://127.0.0.1:1/replacement"
        elif drift == "action":
            changed.cases[0].browser_task.actions[0].selector = "#other"
        elif drift == "assertion":
            changed.cases[0].browser_task.assertions[0].expected = 2
        elif drift == "browser":
            changed.environments[0].browser = "firefox"
        elif drift == "viewport":
            changed.environments[0].viewport = "800x600"
        arguments = {"action": "execute_approved_plan", "plan": changed.model_dump(mode="json"),
            "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"]}
        queue = CompatibilityRunnerService(settings=settings_for(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=queue)
        tc = execution_context(formal_harness, formal, arguments)
        result = await runtime.handle(arguments, tc)
        if drift == "none":
            assert result["status"] == "partial" and result["phase"] == "dispatching"
            [task] = await queue.list_tasks()
            assert task.mode_calls[0]["arguments"]["task"] == plan.cases[0].browser_task.model_dump(mode="json")
        else:
            assert result["error"] == "fixed_compatibility_plan_mismatch"
            assert tc.non_execution.reason == "fixed_compatibility_plan_mismatch"
            assert await queue.list_tasks() == [] and not queue._state_path.exists()
        assert await formal.env.cases.get_version(formal.version.id) == formal.version
        assert (await formal.store.get_item(formal.item.id)).status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["none", "legacy", "bad-binding", "bad-origin", "missing-attempt"])
async def test_child_identity_comes_from_original_binding_and_grants_no_case_permission(tmp_path, drift):
    from src.application.compatibility.mode_context import mode_call_scope
    from tests.test_compatibility_dispatch_result import original

    _runtime, queue, _jobs, origin, *_ = await original(tmp_path, plan=browser_plan())
    task = (await queue.list_tasks())[0]
    task.metadata.update(project_id="report-project", run_id="report-run", run_item_id="report-item",
        attempt_id="report-attempt", case_execution_managed=True)
    if drift == "legacy":
        task.metadata.pop("case_action_origin")
        session_id, turn_id, identity = mode_call_scope(task)
        assert identity == {} and session_id == "" and turn_id == task.dispatch_id
    elif drift != "none":
        if drift == "bad-origin":
            task.metadata["case_action_origin"]["tool_key"] = "browser-control"
        elif drift == "bad-binding":
            task.metadata["case_action_origin"]["case_action_binding"]["context_sha256"] = "bad"
        else:
            task.metadata["case_action_origin"]["case_action_binding"]["attempt_id"] = ""
        with pytest.raises(ValueError):
            mode_call_scope(task)
    else:
        session_id, turn_id, identity = mode_call_scope(task)
        assert session_id == origin.session_id and turn_id == task.dispatch_id != origin.turn_id
        binding = origin.metadata["case_action_binding"]
        assert identity == {**{k: binding[k] for k in (
            "project_id", "run_id", "run_item_id", "plan_id", "attempt_id")}, "test_run_id": binding["run_id"]}
        assert "case_action_binding" not in identity and "case_execution_managed" not in identity


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("browser", "unknown-browser"), ("viewport", "desktop"), ("viewport", "-1x2")])
async def test_invalid_fixed_launch_rejects_before_queue_without_changing_the_plan(tmp_path, field, value):
    from types import SimpleNamespace

    plan = browser_plan()
    setattr(plan.environments[0], field, value)
    before = plan.model_dump(mode="json")
    queue = CompatibilityRunnerService(settings=settings_for(tmp_path))
    runtime = CompatibilityTestingModeRuntime(runner_service=queue)
    tc = SimpleNamespace(context_bundle={}, session_id="session", turn_id="turn")
    result = await runtime.handle({"action": "execute_approved_plan", "plan": before}, tc)
    assert result["status"] == "failed" and result["error"] == "invalid_browser_environment"
    assert await queue.list_tasks() == [] and not queue._state_path.exists()
    assert plan.model_dump(mode="json") == before


def test_actual_f657_native_api_job_keeps_its_original_scope_after_identity_fix():
    import json
    from pathlib import Path
    from src.application.compatibility.api_observations import _validate_native_job
    from src.application.runtime.tool_job_service import ToolJobService
    from src.runtime.tool_job_store import InMemoryToolJobStore
    from src.schemas.compatibility_runner import CompatibilityQueuedTask, CompatibilityModeExecutionReference
    from src.schemas.tool_job import ToolJobRecord

    sample = json.loads((Path(__file__).parent / "fixtures/compatibility/native_api_legacy_scope.json").read_text(encoding="utf-8"))
    job = ToolJobRecord.model_validate(sample["job"])
    task = CompatibilityQueuedTask.model_validate(sample["task"])
    assert job.session_id == "" and job.turn_id == task.dispatch_id
    assert task.metadata["case_action_origin"]["case_action_binding"]["session_id"]
    _validate_native_job(task, CompatibilityModeExecutionReference.model_validate(sample["reference"]),
        0, sample["job"]["input_payload"], sample["result"], job, ToolJobService(InMemoryToolJobStore()))
