"""The real formal UI matrices publish their own frozen verdict and coverage."""
from copy import deepcopy
import json
from pathlib import Path

import pytest

from src.application.compatibility.matrix_adjudication import adjudicate_matrix
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan
from src.modes.compatibility_testing_mode.report_builder import CompatibilityReportBuilder
from src.schemas.compatibility_runner import CompatibilityQueuedTask
from tests.test_compatibility_dispatch_result import original


def source(index=0):
    data = json.loads((Path(__file__).parent / "fixtures/compatibility/formal_browser_matrix_reports.json")
        .read_text(encoding="utf-8"))[index]
    return data, CompatibilityPlan.model_validate(data["plan"]), [
        CompatibilityQueuedTask.model_validate(row) for row in data["tasks"]]


def report(data, plan, tasks):
    return CompatibilityReportBuilder().build_matrix_markdown(plan, data["matrix"], tasks=tasks,
        selected_case_ids=data["selected_case_ids"], selected_environment_ids=data["selected_environment_ids"])


@pytest.mark.parametrize("index,status,counts", [(0, "通过", "3 / 3"), (1, "失败", "2 / 3")])
def test_original_formal_matrix_report_keeps_domain_verdict_and_selected_scope(index, status, counts):
    data, plan, tasks = source(index)
    before = deepcopy(data), plan.model_dump(mode="json")
    text = report(data, plan, tasks)
    assert "兼容矩阵裁决报告" in text and f"矩阵结论：{status}" in text
    assert "已选环境：1" in text and "已选用例：1" in text and "要求 cell：1" in text
    assert f"断言通过：{counts}" in text
    assert "Counter is one" in text if index == 1 else "失败断言：0" in text
    assert "chrome" in text and "launch" in text
    assert data["matrix"]["cells"][0]["components"]["browser"]["tool_job_id"] in text
    assert (data, plan.model_dump(mode="json")) == before
    assert report(data, plan, tasks) == text


def test_report_retains_unexecuted_selected_environment_and_cannot_promote_a_partial_matrix():
    data, plan, tasks = source()
    rows = [data["matrix"]["cells"][0]["components"]["browser"]]
    data["selected_environment_ids"] = [environment.environment_id for environment in plan.environments]
    data["matrix"] = adjudicate_matrix(plan=plan, tasks=tasks, browser_observations=rows,
        selected_case_ids=data["selected_case_ids"], selected_environment_ids=data["selected_environment_ids"])
    text = report(data, plan, tasks)
    assert "矩阵结论：未裁决" in text and "要求 cell：2" in text
    assert "firefox" in text and "未运行" in text
    assert "断言通过：未裁决" in text and "通过率：未裁决" in text
    assert "通过率：100" not in text


@pytest.mark.parametrize("drift", ["count", "selection", "check", "missing-cell", "plan"])
def test_report_refuses_a_matrix_that_differs_from_its_frozen_projection(drift):
    data, plan, tasks = source()
    if drift == "count":
        data["matrix"]["passed_count"] = 999
    elif drift == "selection":
        data["selected_environment_ids"] = None
    elif drift == "check":
        data["matrix"]["cells"][0]["components"]["browser"]["checks"][0]["passed"] = False
    elif drift == "missing-cell":
        data["matrix"]["cells"] = []
    else:
        plan.product.name = "Different frozen plan"
    with pytest.raises(ValueError):
        report(data, plan, tasks)


@pytest.mark.asyncio
async def test_original_dispatch_query_publishes_a_stable_unassessed_report_without_execution(tmp_path):
    runtime, queue, jobs, origin, _tc, context, arguments = await original(tmp_path)
    before = queue._state_path.read_bytes(), await jobs.get_job_detail(origin.id)
    output = await runtime.handle(arguments, context)
    assert "矩阵结论：未裁决" in output["report_markdown"]
    assert "要求 cell：4" in output["report_markdown"]
    assert await runtime.handle(arguments, context) == output
    assert (queue._state_path.read_bytes(), await jobs.get_job_detail(origin.id)) == before
