"""A real matrix failure creates a new frozen regression and preserves its parent."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport

from src.api.routes.run_management import router
from src.application.runtime.case_action_binding import _digest
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.application.test_runs.agent_regression_service import AgentRegressionService
from src.application.test_runs.run_service import TestRunService as RunService
from src.schemas.browser_task import BrowserTaskDefinition
from src.schemas.case_management import TestCaseVersionCreateRequest as VersionRequest
from src.schemas.run_management import TestRunDetail as RunDetail
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_query_controlled_case import (
    pytestmark as original_marks, harness, reviewed_domain, formal_harness, TRANSPORTS, run_native_query,
)
from tests.test_live_browser_leases import harness as browser_harness
from tests.test_native_browser_task import page_target, native_task


pytestmark = [*original_marks, pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
    reason="requires owned loopback page, leased Chromium and original formal stores")]


@asynccontextmanager
async def claimed_regression(h, detail, env, store):
    now = datetime.now(timezone.utc)
    [(item, attempt)] = await store.claim_items(run_id=detail.run.id, worker_id="compatibility-regression-source",
        limit=1, lease_seconds=300, now=now)
    await store.start_item(item.id, attempt.lease_token, datetime.now(timezone.utc))
    fixed = await store.get_execution_detail(detail.run.id, item.id, attempt.id)
    selected = next(row for row in fixed.items if row.id == item.id)
    version = await env.cases.get_version(selected.case_version_id)
    context = build_agent_case_context(fixed, selected, version)
    yield SimpleNamespace(env=env, project=await env.projects.get(detail.run.project_id),
        store=store, detail=fixed, item=selected, version=version, context=context,
        attempt=attempt, fixed=fixed.run.plan_snapshot.plan)


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_failed_native_browser_matrix_creates_and_executes_a_fresh_original_version_regression(
        formal_harness, browser_harness, tmp_path, page_target, transport):
    h = formal_harness
    env, store, suites, creator, *_ = h.reviewed_domain
    url, requests, fault = page_target
    plan = browser_plan(url + "reviewed")
    definition = native_task(url + "reviewed")
    definition["task_id"] = "launch"
    plan.cases[0].browser_task = BrowserTaskDefinition.model_validate(definition)
    plan.cases[0].assertions = [row["description"] for row in definition["assertions"]]
    fault[0] = True
    await run_native_query(h, tmp_path / "parent", transport, "reported", plan=plan,
        browser_harness=browser_harness, browser_expected_passed=False, target_requests=requests)
    original = json.loads((tmp_path / "parent/compatibility-query-outcome.json").read_text(encoding="utf-8"))
    parent = await store.get_run(original["run"]["run"]["id"])
    assert parent.model_dump(mode="json") == original["run"]
    assert parent.run.status == "completed" and len(parent.results) == 1
    failure = parent.results[0]
    assert failure.status == "failed" and failure.actual["verification_results"][0]["failed_count"] == 1
    assert original["public_verifications"][1]["status"] == "failed"
    assert original["query_job"]["output_payload"]["matrix_adjudication"]["failed_count"] == 1
    assert requests == ["/reviewed"] and not await browser_harness.manager.usage_snapshot()
    parent_requests = tuple(requests)
    parent_before = deepcopy(parent)
    original_version = await env.cases.get_version(failure.case_version_id)

    # A newer reviewed version exists; an unoverridden regression must keep
    # the failed Attempt's original version, matrix and evidence criterion.
    revised = deepcopy(original_version.business_content())
    revised["compatibility_plan"]["product"]["name"] = "NEW_ACTIVE_VERSION_MUST_NOT_REPLACE_FAILED_VERSION"
    newer = await env.cases.create_version(failure.case_id, VersionRequest(content_json=revised,
        source_refs=[{"source_type": "manual", "source_id": "compatibility-regression-version-probe"}],
        model_key="manual", prompt_version="manual", skill_versions={"manual": "v1"}))
    await env.cases.submit_review(failure.case_id)
    await env.cases.activate(failure.case_id)
    assert (await env.cases.get_case(failure.case_id)).active_version_id == newer.id
    assert newer.id != failure.case_version_id
    assert await store.get_run(parent.run.id) == parent_before

    runs = RunService(store=store, project_service=env.projects, suite_service=suites,
        test_case_service=env.cases, session_store=h.store)
    runs.set_agent_regression_service(AgentRegressionService(plan_store=env.store,
        plan_run_service=creator, planning_service=env.service, run_store=store))
    app = FastAPI()
    app.state.test_run_service = runs
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://regression/api/v1") as client:
        response = await client.post(f"/runs/{parent.run.id}/regression",
            json={"result_ids": [failure.id, failure.id]})
        assert response.status_code == 201, response.text
        regression = RunDetail.model_validate(response.json())
        assert regression.run.id != parent.run.id
        assert regression.run.parent_run_id == parent.run.id and regression.run.run_kind == "regression"
        assert regression.run.execution_strategy == "agent" and regression.run.mode_key == "compatibility_testing"
        assert regression.run.plan_snapshot.plan.id != parent.run.plan_snapshot.plan.id
        assert regression.run.suite_id != parent.run.suite_id
        assert len(regression.items) == 1 and regression.results == [] and regression.attempts == []
        item = regression.items[0]
        assert item.id != failure.run_item_id and item.status == "queued" and item.attempt_no == 0
        assert item.result_id is None and item.regression_source_result_id == failure.id
        assert item.case_id == failure.case_id and item.case_version_id == failure.case_version_id != newer.id
        source = regression.run.plan_snapshot.regression
        assert source.parent_run_id == parent.run.id
        assert source.source_results == {item.plan_item_key: failure.id}
        assert source.version_overrides == {}
        assert await store.get_run(parent.run.id) == parent_before
        assert not await store.claim_items(run_id=parent.run.id, worker_id="cannot-reset-parent",
            limit=1, lease_seconds=30, now=datetime.now(timezone.utc))

        requests.clear()  # New run's counter only; the complete parent observation is retained above/on disk.
        fault[0] = False
        async with claimed_regression(h, regression, env, store) as fixed:
            assert fixed.item.regression_source_result_id == failure.id
            assert fixed.attempt.id != failure.attempt_id
            assert fixed.version.id == original_version.id
            assert fixed.context.steps[0].content_json == original_version.business_content()
            assert _digest(fixed.context.steps[0].content_json["compatibility_plan"]) == _digest(plan.model_dump(mode="json"))
            await run_native_query(h, tmp_path / "regression", transport, "reported", plan=plan,
                formal_context=claimed_fixed(fixed), browser_harness=browser_harness,
                browser_expected_passed=True, target_requests=requests)

        completed = await store.get_run(regression.run.id)
        assert completed.run.status == "completed" and len(completed.results) == 1
        result = completed.results[0]
        assert result.status == "passed" and result.regression_source_result_id == failure.id
        assert result.id != failure.id and result.attempt_id != failure.attempt_id
        assert result.case_version_id == failure.case_version_id
        assert requests == ["/reviewed"] and parent_requests == ("/reviewed",)
        assert not await browser_harness.manager.usage_snapshot()
        assert await store.get_run(parent.run.id) == parent_before
        assert not await store.claim_items(run_id=completed.run.id, worker_id="cannot-reset-regression",
            limit=1, lease_seconds=30, now=datetime.now(timezone.utc))
        rejected = await client.post(f"/runs/{completed.run.id}/regression", json={"result_ids": [result.id]})
        assert rejected.status_code == 409, rejected.text
        assert await store.get_run(parent.run.id) == parent_before
        assert await store.get_run(completed.run.id) == completed
        (tmp_path / "compatibility-regression-lifecycle.json").write_text(json.dumps({
            "transport": transport, "parent": parent_before.model_dump(mode="json"),
            "regression_created": regression.model_dump(mode="json"), "regression_completed": completed.model_dump(mode="json"),
            "original_version_id": original_version.id, "new_active_version_id": newer.id,
            "parent_requests": list(parent_requests), "regression_requests": requests,
            "passed_result_regression_rejection": rejected.status_code,
        }, indent=2), encoding="utf-8")


@asynccontextmanager
async def claimed_fixed(fixed):
    yield fixed
