"""Fixed compatibility cells receive one independent domain adjudication."""
from copy import deepcopy

import pytest

from src.modes.compatibility_testing_mode.contracts import CompatibilityCase, CompatibilityPlan
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from tests.test_compatibility_browser_execution import browser_case, browser_plan
from tests.test_compatibility_api_execution import api_case
from src.modes.compatibility_testing_mode.contracts import CompatibilityRunnerTask, RunnerSelector
from src.application.compatibility.case_verification import verify_compatibility_case_job
from src.schemas.case_execution import AgentCaseExecutionContext, CaseExecutionStep
from src.schemas.case_planning import FormalCasePlanItem
from types import SimpleNamespace


def browser_matrix():
    plan = browser_plan("https://example.com/fixed")
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:2]
    tasks = [CompatibilityRunnerTask(task_id="task", environment_id=plan.environments[0].environment_id,
        case_ids=[case.case_id for case in plan.cases], runner_selector=RunnerSelector(provider="local_browser"),
        mode_calls=[])]
    rows = [{"task_id": "task", "environment_id": tasks[0].environment_id, "case_id": case.case_id,
        "status": "passed", "assertion_count": 1, "passed_count": 1, "failed_count": 0,
        "checks": [{"passed": True}], "environment_verified": True, "environment_status": "matched"}
        for case in plan.cases]
    return plan, tasks, rows


def test_all_fixed_browser_cells_with_matched_environment_publish_assessed_passed():
    plan, tasks, rows = browser_matrix()
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=rows)
    assert result["adjudication_status"] == "assessed"
    assert result["status"] == "passed" and result["assertion_count"] == 2
    assert result["passed_count"] == 2 and result["failed_count"] == 0
    assert result["reason"] == "native_browser_matrix_adjudicated"


@pytest.mark.parametrize("change,expected_status,expected_adjudication", [
    ("failed", "failed", "assessed"),
    ("not_run", "not_run", "not_assessed"),
    ("environment", "not_run", "not_assessed"),
    ("runner_pass_claim", "not_run", "not_assessed"),
])
def test_matrix_does_not_promote_failed_missing_or_unverifiable_cells(change, expected_status, expected_adjudication):
    plan, tasks, rows = browser_matrix()
    changed = deepcopy(rows)
    if change == "failed":
        changed[0]["status"] = "failed"
        changed[0]["passed_count"] = 0
        changed[0]["failed_count"] = 1
    elif change == "not_run":
        changed[0]["status"] = "not_run"
        changed[0]["checks"] = []
    elif change == "environment":
        changed[0]["environment_verified"] = False
        changed[0]["environment_status"] = "unverifiable"
    else:
        changed[0]["checks"] = [{"passed": True}]
        changed[0]["runner_passed"] = True
        changed[0]["status"] = "not_run"
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=changed)
    assert result["status"] == expected_status
    assert result["adjudication_status"] == expected_adjudication


def test_api_observation_without_environment_verification_cannot_assess_matrix():
    plan = browser_plan("https://example.com/fixed")
    plan.environments = plan.environments[:1]
    plan.cases = [CompatibilityCase.model_validate(api_case("https://example.com/fixed"))]
    tasks = [CompatibilityRunnerTask(task_id="task", environment_id=plan.environments[0].environment_id,
        case_ids=[plan.cases[0].case_id], runner_selector=RunnerSelector(provider="local_browser"), mode_calls=[])]
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks, browser_observations=[],
        api_observations=[{"task_id": "task", "environment_id": tasks[0].environment_id,
            "case_id": plan.cases[0].case_id, "status": "passed", "assertion_count": 2,
            "passed_count": 2, "failed_count": 0, "checks": [{"passed": True}, {"passed": True}],
            "environment_verified": False, "execution_authority": False}])
    assert result["status"] == "not_run" and result["adjudication_status"] == "not_assessed"


def test_formal_case_check_consumes_only_a_query_job_matrix_adjudication():
    plan, tasks, rows = browser_matrix()
    payload = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=rows)
    payload["plan_sha256"] = __import__("hashlib").sha256(
        __import__("json").dumps(plan.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    context = AgentCaseExecutionContext(project_id="p", run_id="r", run_item_id="i", plan_id="plan",
        objective="matrix", target_key="target",
        steps=[CaseExecutionStep(item=FormalCasePlanItem(key="target", kind="target", reason="matrix",
            evidence_ids=["e"], case_id="case", case_version_id="version"), phase="case",
            content_json={"compatibility_plan": plan.model_dump(mode="json")})])
    job = SimpleNamespace(id="query-job", call_id="query-call",
        output_payload={"scope": "compatibility_dispatch_observation_only",
            "execution_authority": False, "matrix_adjudication": payload})
    check = verify_compatibility_case_job(context, context.steps[0], plan, job)
    assert check["status"] == "passed" and check["reason"] == "native_browser_matrix_adjudicated"
