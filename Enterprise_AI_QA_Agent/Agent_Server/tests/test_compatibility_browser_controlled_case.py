"""Reviewed browser tasks traverse the original graph, approvals and native bridge."""
import json
import os

import pytest

from src.schemas.browser_task import BrowserTaskDefinition
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_query_controlled_case import (
    pytestmark as original_marks, harness, reviewed_domain, formal_harness, TRANSPORTS, run_native_query,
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
