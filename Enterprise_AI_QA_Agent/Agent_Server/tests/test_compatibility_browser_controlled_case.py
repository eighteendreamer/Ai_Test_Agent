"""Reviewed browser tasks traverse the original graph, approvals and native bridge."""
import json
import os

import pytest

from src.schemas.browser_task import BrowserTaskDefinition
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_browser_matrix import extend_matrix
from tests.test_compatibility_query_controlled_case import (
    pytestmark as original_marks, harness, reviewed_domain, formal_harness, TRANSPORTS, compatibility_case,
    run_native_query,
)
from tests.test_live_browser_leases import harness as browser_harness
from tests.test_native_browser_task import page_target, native_task


pytestmark = [*original_marks, pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
    reason="requires owned loopback page, leased Chromium and original PG/Redis")]


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("broken", [False, True])
async def test_reviewed_native_browser_query_reaches_real_page_and_formal_verdict(
        formal_harness, browser_harness, tmp_path, page_target, transport, broken):
    url, requests, fault = page_target
    fault[0] = broken
    plan = browser_plan(url + "reviewed")
    definition = native_task(url + "reviewed")
    definition["task_id"] = "launch"
    plan.cases[0].browser_task = BrowserTaskDefinition.model_validate(definition)
    plan.cases[0].assertions = [row["description"] for row in definition["assertions"]]
    await run_native_query(formal_harness, tmp_path, transport, "reported", plan=plan,
        browser_harness=browser_harness, browser_expected_passed=not broken, target_requests=requests)
    outcome = json.loads((tmp_path / "compatibility-query-outcome.json").read_text(encoding="utf-8"))
    assert requests == ["/reviewed"]
    [result] = outcome["run"]["results"]
    assert result["status"] == ("failed" if broken else "passed")
    [verification] = result["actual"]["verification_results"]
    [check] = verification["metadata"]["checks"]
    assert check["method"] == "server_compatibility"
    assert check["status"] == ("failed" if broken else "passed")
    matrix = outcome["query_job"]["output_payload"]["matrix_adjudication"]
    assert matrix["adjudication_status"] == "assessed"
    assert matrix["assertion_count"] == 3
    assert matrix["passed_count"] == (2 if broken else 3)
    assert matrix["failed_count"] == (1 if broken else 0)
    markdown = outcome["query_job"]["output_payload"]["report_markdown"]
    assert f'矩阵结论：{"失败" if broken else "通过"}' in markdown
    assert f'断言通过：{2 if broken else 3} / 3' in markdown
    assert matrix["cells"][0]["components"]["browser"]["tool_job_id"] in markdown
    tool_message = json.loads(outcome["native_messages"][4]["data"]["content"])
    assert tool_message["output"]["report_markdown"] == markdown


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("broken", [False, True])
async def test_reviewed_cross_engine_matrix_keeps_all_cells_in_the_formal_result(
        formal_harness, browser_harness, tmp_path, page_target, transport, broken):
    url, requests, fault = page_target
    plan = browser_plan(url + "reviewed")
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:1]
    definition = native_task(url + "reviewed")
    definition["task_id"] = "launch"
    plan.cases[0].browser_task = BrowserTaskDefinition.model_validate(definition)
    plan.cases[0].assertions = [row["description"] for row in definition["assertions"]]
    extend_matrix(plan)
    statuses = {(env.environment_id, case.case_id): not (broken and env.environment_id == "firefox")
        for env in plan.environments for case in plan.cases}

    def before_task(environment_id):
        fault[0] = broken and environment_id == "firefox"

    await run_native_query(formal_harness, tmp_path, transport, "reported", plan=plan,
        formal_context=compatibility_case(formal_harness, plan, selected_subset=False),
        browser_harness=browser_harness, browser_cells=statuses, before_browser_task=before_task,
        target_requests=requests, model_budget_version=3)
    outcome = json.loads((tmp_path / "compatibility-query-outcome.json").read_text(encoding="utf-8"))
    assert requests == ["/reviewed"] * 4
    assert len(outcome["runner_tasks"]) == 2 and len(outcome["native_browser_jobs"]) == 4
    assert len(outcome["browser_evidence_by_job"]) == 4
    artifact_uris = [artifact["uri"] for evidence in outcome["browser_evidence_by_job"].values()
        for artifact in evidence["artifacts"]]
    assert len(artifact_uris) == len(set(artifact_uris)) == 24
    budget = outcome["model_budget"]["policy"]
    assert (budget["schema_version"], budget["max_calls"], budget["max_tokens"]) == (3, 8, 500_000)
    assert [row["archived_tool_count"] for row in outcome["budget_requests"]] == [0, 1, 2]
    last_request = outcome["budget_requests"][-1]
    assert last_request["reserved_input_tokens"] < last_request["archive_bytes"]
    [result] = outcome["run"]["results"]
    assert result["status"] == ("failed" if broken else "passed")
    query = outcome["query_job"]["output_payload"]
    matrix = query["matrix_adjudication"]
    assert matrix["status"] == result["status"] and matrix["assertion_count"] == 12
    assert matrix["passed_count"] == (10 if broken else 12) and matrix["failed_count"] == (2 if broken else 0)
    assert [(cell["environment_id"], cell["case_id"]) for cell in matrix["cells"]] == [
        ("chrome", "launch"), ("chrome", "navigation"), ("firefox", "launch"), ("firefox", "navigation")]
    requirements = {env.environment_id: env for env in plan.environments}
    for cell in matrix["cells"]:
        key = cell["environment_id"], cell["case_id"]
        assert cell["status"] == ("passed" if statuses[key] else "failed")
        assert cell["environment_verified"] is True
        observed = cell["components"]["browser"]["browser_environment"]
        expected = requirements[cell["environment_id"]]
        assert (observed["browser_type"], observed["browser_version"]) == (expected.browser, expected.browser_version)
        assert f'{observed["viewport"]["width"]}x{observed["viewport"]["height"]}' == expected.viewport
    assert outcome["public_verifications"][1]["metadata"]["matrix_adjudication"] == matrix
    [verification] = result["actual"]["verification_results"]
    [check] = verification["metadata"]["checks"]
    assert check["method"] == "server_compatibility" and check["actual"] == matrix
    assert "要求 cell：4" in query["report_markdown"]
    assert f'断言通过：{10 if broken else 12} / 12' in query["report_markdown"]
    tool_message = json.loads(outcome["native_messages"][4]["data"]["content"])
    assert tool_message["output"]["matrix_adjudication"] == matrix
    assert tool_message["output"]["report_markdown"] == query["report_markdown"]
