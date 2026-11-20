"""A separately approved catalog plan cannot replace a claimed Smoke version."""
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
from uuid import uuid4

import pytest

from src.application.runtime.case_action_binding import bind_case_action
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.modes.smoke_testing_mode.contracts import (
    SmokeApiStep, SmokeAssertion, SmokeCase, SmokeExecutionPlan, SmokeStep,
)
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from src.schemas.case_management import TestCaseVersionCreateRequest as VersionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_live_postgres_concurrency import _drop_tables
from tests.test_rustfs_scoped_runtime import scoped_storage
from tests.test_smoke_controlled_case import health_target, smoke_case


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
        "RUN_LIVE_PLAN_RUN_CREATION", "RUN_LIVE_POSTGRES_TESTS", "RUN_LIVE_RUSTFS_TESTS",
    )), reason="requires original formal stores, isolated Smoke catalog and scoped RustFS"),
]


def health_plan(target):
    assertion = SmokeAssertion(kind="status_code", target=target, expected=200)
    return SmokeExecutionPlan(title="Pinned Smoke plan", target_url=target, cases=[SmokeCase(
        title="GET health", case_type="api", assertions=[assertion], steps=[SmokeStep(
            title="GET health", step_type="api", assertions=[assertion],
            api=SmokeApiStep(method="GET", url=target, expected_status=200))])])


@asynccontextmanager
async def smoke_catalog(h, objects, projects):
    runtime = SmokeTestingModeRuntime(settings=h.settings, artifact_storage_service=objects, project_service=projects)
    catalog = runtime._plan_store._catalog_store
    suffix, tables = uuid4().hex[:12], []
    for field in ("plan", "version", "run", "regression", "binding"):
        table = "smoke_pin_" + field + "_" + suffix
        setattr(catalog, field + "_table", table)
        tables.insert(0, table)
    try:
        await runtime._plan_store.initialize()
        yield runtime
    finally:
        _drop_tables(h.settings, tables)


@pytest.mark.parametrize("drift", ["target", "plan-id", "selection", "missing-binding", "binding-drift"])
async def test_approved_catalog_drift_cannot_replace_the_claimed_smoke_plan(formal_harness, tmp_path, drift):
    h = formal_harness
    with health_target(200) as (target, requests):
        plan = health_plan(target)
        async with scoped_storage(tmp_path, object_patterns=("smoke-plans/*",)) as (objects, _admin, _bucket):
            h.settings.storage = objects._settings.storage.model_copy(deep=True)
            async with smoke_case(h, plan) as formal, smoke_catalog(h, objects, formal.env.projects) as runtime:
                frozen = deepcopy(formal.context)
                changed = plan.model_copy(deep=True)
                if drift == "target":
                    changed.target_url = target.replace("/health", "/replacement")
                    changed.cases[0].steps[0].api.url = changed.target_url
                elif drift == "plan-id":
                    changed.plan_id = "smoke_" + uuid4().hex[:12]
                saved, warnings = await runtime._plan_store.save_plan_version(changed)
                assert warnings == []
                arguments = {"action": "execute_approved_plan", "plan_id": saved.plan_id, "plan_version": saved.version,
                    "_case_action": {"item_key": "target"}}
                if drift == "selection":
                    arguments["selected_indices"] = [99]
                bundle = {**formal.context.runtime_context(), "case_execution_managed": True,
                    "attempt_id": formal.attempt.id}
                binding = bind_case_action(bundle=bundle, arguments=arguments, session_id=h.session_id, turn_id="pin-check")
                if drift == "missing-binding":
                    binding = None
                elif drift == "binding-drift":
                    binding = binding.model_copy(update={"context_sha256": "0" * 64})
                context = ToolExecutionContext(session_id=h.session_id, turn_id="pin-check", trace_id="pin-check",
                    user_message="Execute the fixed plan", normalized_input="Execute the fixed plan",
                    context_bundle=bundle, case_action_binding=binding, server_approval_granted=True)
                result = await runtime.handle({k: v for k, v in arguments.items() if k != "_case_action"}, context)
                (tmp_path / "smoke-plan-drift.json").write_text(json.dumps({
                    "drift": drift, "fixed_case_version_id": formal.version.id,
                    "fixed_plan": frozen.steps[0].content_json["smoke_plan"], "catalog_plan": saved.model_dump(mode="json"),
                    "actual_http": requests, "result": result,
                }, indent=2), encoding="utf-8")
                assert requests == [], "A separately approved plan reached a target outside the claimed fixed plan"
                assert result["error"] == "fixed_smoke_plan_mismatch" and result["status"] == "failed"
                assert context.non_execution.stage == "input_validation"
                assert context.non_execution.reason == "fixed_smoke_plan_mismatch"
                assert formal.context == frozen
                assert await formal.env.cases.get_version(formal.version.id) == formal.version
                assert (await formal.store.get_item(formal.item.id)).status == "running"


async def test_claimed_smoke_version_survives_new_activation_and_original_store_receipts(formal_harness, tmp_path):
    h = formal_harness
    with health_target(200) as (target, requests):
        plan = health_plan(target)
        async with scoped_storage(tmp_path, object_patterns=("smoke-plans/*",)) as (objects, _admin, _bucket):
            h.settings.storage = objects._settings.storage.model_copy(deep=True)
            async with smoke_case(h, plan) as formal, smoke_catalog(h, objects, formal.env.projects) as runtime:
                revised = deepcopy(formal.version.content_json)
                revised["smoke_plan"]["target_url"] = target.replace("/health", "/new-active")
                revised["smoke_plan"]["cases"][0]["steps"][0]["api"]["url"] = revised["smoke_plan"]["target_url"]
                newer = await formal.env.cases.create_version(formal.version.case_id, VersionRequest(
                    content_json=revised, execution_notes="The claimed version must remain original.",
                    source_refs=[{"source_type": "manual", "source_id": "new-smoke-version"}],
                    model_key="manual", prompt_version="manual-v2", skill_versions={"manual": "v2"}))
                await formal.env.cases.submit_review(formal.version.case_id)
                await formal.env.cases.activate(formal.version.case_id)
                assert (await formal.env.cases.get_case(formal.version.case_id)).active_version_id == newer.id
                assert newer.id != formal.item.case_version_id == formal.version.id
                saved, warnings = await runtime._plan_store.save_plan_version(plan)
                assert warnings == []
                saved.updated_at = "2026-11-21T00:00:00+00:00"
                approved, warnings = await runtime._plan_store.save_approved_plan(saved)
                assert warnings == [] and approved.status == "approved_for_execution"
                assert approved.rustfs_uris["approved_plan_uri"]
                arguments = {"action": "execute_approved_plan", "plan_id": saved.plan_id, "plan_version": saved.version,
                    "selected_indices": [1], "_case_action": {"item_key": "target"}}
                bundle = {**formal.context.runtime_context(), "case_execution_managed": True,
                    "attempt_id": formal.attempt.id}
                context = ToolExecutionContext(session_id=h.session_id, turn_id="old-version", trace_id="old-version",
                    user_message="Use the claimed original version", normalized_input="Use the claimed original version",
                    context_bundle=bundle, server_approval_granted=True, case_action_binding=bind_case_action(
                        bundle=bundle, arguments=arguments, session_id=h.session_id, turn_id="old-version"))
                result = await runtime.handle({k: v for k, v in arguments.items() if k != "_case_action"}, context)
                assert requests == [{"path": "/health", "status": 200}]
                assert result["status"] == "completed" and result["storage_warnings"] == []
                assert context.non_execution is None
                detail = await formal.store.get_execution_detail(formal.detail.run.id, formal.item.id, formal.attempt.id)
                assert build_agent_case_context(detail, formal.item, formal.version) == formal.context
                assert await formal.env.cases.get_version(formal.version.id) == formal.version
                (tmp_path / "smoke-original-version.json").write_text(json.dumps({
                    "original_version_id": formal.version.id, "new_active_version_id": newer.id,
                    "actual_http": requests, "original_context_retained": True, "result": result,
                }, indent=2), encoding="utf-8")


@pytest.mark.parametrize("phase,item_key", [("before", "seed"), ("after", "after-read")])
async def test_owned_smoke_preparations_use_original_frozen_instructions(
        formal_harness, tmp_path, phase, item_key):
    h = formal_harness
    with health_target(200) as (target, requests):
        plan = health_plan(target)
        async with scoped_storage(tmp_path, object_patterns=("smoke-plans/*",)) as (objects, _admin, _bucket):
            h.settings.storage = objects._settings.storage.model_copy(deep=True)
            async with smoke_case(h, plan, with_preparations=True) as formal, smoke_catalog(
                    h, objects, formal.env.projects) as runtime:
                frozen_plan = plan.model_dump(mode="json")
                saved, warnings = await runtime._plan_store.save_plan_version(plan)
                assert warnings == []
                step = next(step for step in formal.context.steps if step.item.key == item_key)
                assert step.phase == phase and step.item.kind == "prepare" and step.content_json is None
                assert step.item.instructions["smoke_plan"] == frozen_plan
                arguments = {"action": "execute_approved_plan", "plan_id": saved.plan_id, "plan_version": saved.version,
                    "_case_action": {"item_key": item_key}}
                bundle = {**formal.context.runtime_context(), "case_execution_managed": True,
                    "attempt_id": formal.attempt.id}
                context = ToolExecutionContext(session_id=h.session_id, turn_id="owned-phase", trace_id="owned-phase",
                    user_message="Use the original fixed instructions", normalized_input="Use the original fixed instructions",
                    context_bundle=bundle, server_approval_granted=True, case_action_binding=bind_case_action(
                        bundle=bundle, arguments=arguments, session_id=h.session_id, turn_id="owned-phase"))
                result = await runtime.handle({k: v for k, v in arguments.items() if k != "_case_action"}, context)
                (tmp_path / "smoke-owned-phase.json").write_text(json.dumps({
                    "phase": phase, "item_key": item_key, "actual_http": requests, "result": result,
                    "original_context": formal.context.execution_json(),
                }, indent=2), encoding="utf-8")
                assert requests == [{"path": "/health", "status": 200}]
                assert result["status"] == "completed" and result["storage_warnings"] == []
                assert context.non_execution is None
