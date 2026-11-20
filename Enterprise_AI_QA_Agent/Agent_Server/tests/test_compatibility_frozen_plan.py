"""A model-approved matrix cannot replace a claimed reviewed compatibility case."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace

import pytest

from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.case_action_binding import bind_case_action
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.modes.compatibility_testing_mode.contracts import (
    CompatibilityCase, CompatibilityPlan, CompatibilityStep, EnvironmentSpec,
    ProductProbeSummary, ProductProfile,
)
from src.modes.compatibility_testing_mode.runtime import CompatibilityTestingModeRuntime
from src.schemas.case_management import TestCaseVersionCreateRequest as VersionRequest
from src.schemas.case_planning import CasePlanningPolicy, CasePlanningRequest, CasePlanRunRequest
from src.schemas.project import ProjectCreateRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_case_planning import active_case, SequenceModel, finish, item
from tests.test_compatibility_runner_service import _Settings


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
        "RUN_LIVE_PLAN_RUN_CREATION", "RUN_LIVE_POSTGRES_TESTS",
    )), reason="requires original reviewed versions, frozen suites and claimed RunItems"),
]


def matrix_plan():
    return CompatibilityPlan(
        plan_id="reviewed-matrix", product=ProductProfile(
            product_profile_id="reviewed-product", name="Reviewed product", product_type="web",
            entrypoint="http://127.0.0.1:1/reviewed"),
        probe=ProductProbeSummary(product_type="web"),
        environments=[EnvironmentSpec(environment_id=key, name=key, provider="local_browser",
            browser=key, availability="available") for key in ("chrome", "firefox")],
        cases=[CompatibilityCase(case_id=key, name=key, assertions=["reviewed assertion"],
            steps=[CompatibilityStep(action="open", target="/reviewed", assertion="reviewed assertion")])
            for key in ("launch", "navigation")],
    )


@asynccontextmanager
async def compatibility_case(h, plan, *, with_preparations=False, selected_subset=True):
    env, store, _suites, creator, *_ = h.reviewed_domain
    project = await env.projects.create(ProjectCreateRequest(
        project_key="fixed-compatibility", name="Fixed compatibility"))
    content = {"objective": "Queue only the reviewed compatibility matrix",
        "compatibility_plan": plan.model_dump(mode="json")}
    if selected_subset:
        content.update(selected_case_ids=["launch"], selected_environment_ids=["chrome"])
    bundle = await active_case(env, project, "fixed-compatibility", content, mode="compatibility_testing")
    await env.service.save_policy(project.id, CasePlanningPolicy(action_binding_protocol="case-action-binding-v1"))

    def decision(context):
        target = item(context, "fixed-compatibility", key="target")
        if not with_preparations:
            return finish(target)
        target["depends_on"] = ["seed"]
        def preparation(key, dependencies):
            return {"key": key, "kind": "prepare", "reason": "Use the owned reviewed matrix",
                "evidence_ids": target["evidence_ids"], "depends_on": dependencies,
                "instructions": deepcopy(content)}
        return finish(preparation("seed", []), target, preparation("after-read", ["target"]))

    env.service._models = SequenceModel(decision)
    fixed = await env.service.create(project.id, CasePlanningRequest(
        objective=content["objective"], candidate_case_ids=[bundle.case.id]))
    assert fixed.status == "planned"
    session = await h.store.get_session(h.session_id)
    session.project_id, session.mode_key = project.id, "compatibility_testing"
    await h.store.save_session(session)
    h.sessions._project_service = env.projects
    creator._sessions = h.store
    detail = await creator.create(project.id, fixed.id, CasePlanRunRequest(
        creation_key="fixed-compatibility", mode_key="compatibility_testing", session_id=h.session_id))
    selected, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="compatibility-source",
        limit=1, lease_seconds=300, now=datetime.now(timezone.utc)))[0]
    await store.start_item(selected.id, attempt.lease_token, datetime.now(timezone.utc))
    detail = await store.get_execution_detail(detail.run.id, selected.id, attempt.id)
    selected = next(row for row in detail.items if row.id == selected.id)
    context = build_agent_case_context(detail, selected, bundle.version)
    assert next(step for step in context.steps if step.item.key == "target").content_json == content
    assert selected.status == "running" and selected.case_version_id == bundle.version.id
    assert next(row for row in detail.attempts if row.id == attempt.id).plan_snapshot_identity is not None
    yield SimpleNamespace(env=env, project=project, store=store, detail=detail, item=selected,
        version=bundle.version, context=context, attempt=attempt, fixed=fixed)


def execution_context(h, formal, arguments, *, item_key="target"):
    bundle = {**formal.context.runtime_context(), "case_execution_managed": True,
        "attempt_id": formal.attempt.id}
    return ToolExecutionContext(session_id=h.session_id, turn_id="fixed-matrix", trace_id="fixed-matrix",
        user_message="Queue the frozen matrix", normalized_input="Queue the frozen matrix",
        context_bundle=bundle, server_approval_granted=True, case_action_binding=bind_case_action(
            bundle=bundle, arguments={**arguments, "_case_action": {"item_key": item_key}},
            session_id=h.session_id, turn_id="fixed-matrix"))


@pytest.mark.parametrize("drift", [
    "target", "plan-id", "version", "browser", "assertion",
    "case-selection", "environment-selection", "omitted-selection", "missing-binding", "binding-drift",
])
async def test_approved_arguments_cannot_enqueue_a_different_claimed_matrix(formal_harness, tmp_path, drift):
    h = formal_harness
    plan = matrix_plan()
    async with compatibility_case(h, plan) as formal:
        service = CompatibilityRunnerService(settings=_Settings(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=service)
        changed = plan.model_copy(deep=True)
        if drift == "target":
            changed.product.entrypoint = "http://127.0.0.1:1/replacement"
        elif drift == "plan-id":
            changed.plan_id = "other-plan"
        elif drift == "version":
            changed.version += 1
        elif drift == "browser":
            changed.environments[0].browser = "other-browser"
        elif drift == "assertion":
            changed.cases[0].assertions = ["a different assertion"]
        arguments = {"action": "execute_approved_plan", "plan": changed.model_dump(mode="json"),
            "selected_case_ids": ["navigation"] if drift == "case-selection" else ["launch"],
            "selected_environment_ids": ["firefox"] if drift == "environment-selection" else ["chrome"]}
        if drift == "omitted-selection":
            arguments.pop("selected_case_ids")
            arguments.pop("selected_environment_ids")
        context = execution_context(h, formal, arguments)
        if drift == "missing-binding":
            context.case_action_binding = None
        elif drift == "binding-drift":
            context.case_action_binding = context.case_action_binding.model_copy(update={"context_sha256": "0" * 64})
        original = deepcopy(formal.context)
        result = await runtime.handle(arguments, context)
        tasks = await service.list_tasks()
        (tmp_path / "fixed-matrix-result.json").write_text(json.dumps({
            "drift": drift, "reviewed_version_id": formal.version.id,
            "reviewed_matrix": plan.model_dump(mode="json"), "arguments": arguments,
            "queued_tasks": [task.model_dump(mode="json") for task in tasks], "result": result,
        }, indent=2), encoding="utf-8")
        assert tasks == [], "Approval queued a matrix outside the claimed reviewed version"
        assert not service._state_path.exists(), "Rejected input must not publish a Runner queue"
        assert result["status"] == "failed" and result["error"] == "fixed_compatibility_plan_mismatch"
        assert context.non_execution.stage == "input_validation"
        assert context.non_execution.reason == "fixed_compatibility_plan_mismatch"
        assert formal.context == original
        assert await formal.env.cases.get_version(formal.version.id) == formal.version
        assert (await formal.store.get_item(formal.item.id)).status == "running"


async def test_new_activation_does_not_replace_claimed_matrix_or_selected_subset(formal_harness, tmp_path):
    h = formal_harness
    plan = matrix_plan()
    async with compatibility_case(h, plan) as formal:
        revised = deepcopy(formal.version.content_json)
        revised["compatibility_plan"]["product"]["entrypoint"] = "http://127.0.0.1:1/new-active"
        newer = await formal.env.cases.create_version(formal.version.case_id, VersionRequest(
            content_json=revised, execution_notes="The claimed matrix stays original.",
            source_refs=[{"source_type": "manual", "source_id": "new-compatibility-version"}],
            model_key="manual", prompt_version="manual-v2", skill_versions={"manual": "v2"}))
        await formal.env.cases.submit_review(formal.version.case_id)
        await formal.env.cases.activate(formal.version.case_id)
        assert (await formal.env.cases.get_case(formal.version.case_id)).active_version_id == newer.id
        assert newer.id != formal.item.case_version_id
        service = CompatibilityRunnerService(settings=_Settings(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=service)
        arguments = {"action": "execute_approved_plan", "approved_plan": plan.model_dump(mode="json"),
            "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"]}
        context = execution_context(h, formal, arguments)
        result = await runtime.handle(arguments, context)
        assert result["status"] == "partial" and result["phase"] == "dispatching"
        assert result["runner_queue"]["queued_task_count"] == 1 and context.non_execution is None
        restored = CompatibilityRunnerService(settings=_Settings(tmp_path))
        task, = await restored.list_tasks(dispatch_id=result["dispatch_plan"]["dispatch_id"])
        assert task.plan_id == plan.plan_id and task.metadata["plan_version"] == plan.version
        assert task.case_ids == ["launch"] and task.environment_id == "chrome"
        assert task.metadata["product"] == plan.product.model_dump(mode="json")
        assert task.metadata["environment"] == plan.environments[0].model_dump(mode="json")
        assert task.metadata["cases"] == [plan.cases[0].model_dump(mode="json")]
        detail = await formal.store.get_execution_detail(formal.detail.run.id, formal.item.id, formal.attempt.id)
        assert build_agent_case_context(detail, formal.item, formal.version) == formal.context
        assert await formal.env.cases.get_version(formal.version.id) == formal.version


@pytest.mark.parametrize("selection_form", ["omitted", "reversed", "string", "duplicates"])
async def test_all_items_and_equivalent_argument_order_keep_original_dispatch_semantics(
        formal_harness, tmp_path, selection_form):
    h = formal_harness
    plan = matrix_plan()
    async with compatibility_case(h, plan, selected_subset=False) as formal:
        service = CompatibilityRunnerService(settings=_Settings(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=service)
        arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json")}
        if selection_form != "omitted":
            case_ids, environment_ids = ["navigation", "launch"], ["firefox", "chrome"]
            if selection_form == "string":
                case_ids, environment_ids = ",".join(case_ids), ",".join(environment_ids)
            elif selection_form == "duplicates":
                case_ids += ["navigation"]
                environment_ids += ["firefox"]
            arguments.update(selected_case_ids=case_ids, selected_environment_ids=environment_ids)
        context = execution_context(h, formal, arguments)
        result = await runtime.handle(arguments, context)
        tasks = await service.list_tasks()
        assert result["runner_queue"]["queued_task_count"] == len(tasks) == 2
        assert context.non_execution is None
        assert {task.environment_id for task in tasks} == {"chrome", "firefox"}
        assert all(task.case_ids == ["launch", "navigation"] for task in tasks)
        assert [task["environment_id"] for task in result["dispatch_plan"]["tasks"]] == ["chrome", "firefox"]


@pytest.mark.parametrize("phase,item_key", [("before", "seed"), ("after", "after-read")])
async def test_owned_preparations_queue_their_original_frozen_matrix(formal_harness, tmp_path, phase, item_key):
    h = formal_harness
    plan = matrix_plan()
    async with compatibility_case(h, plan, with_preparations=True) as formal:
        step = next(step for step in formal.context.steps if step.item.key == item_key)
        assert step.phase == phase and step.content_json is None
        assert step.item.instructions["compatibility_plan"] == plan.model_dump(mode="json")
        service = CompatibilityRunnerService(settings=_Settings(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=service)
        arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json"),
            "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"]}
        result = await runtime.handle(arguments, execution_context(h, formal, arguments, item_key=item_key))
        task, = await service.list_tasks()
        assert task.case_ids == ["launch"] and task.environment_id == "chrome"
        assert result["status"] == "partial" and result["phase"] == "dispatching"
