from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Lock
from time import monotonic
from uuid import uuid4
from types import SimpleNamespace

import pytest
import httpx
from fastapi import FastAPI

from test_case_planning import SequenceModel, finish, item
from test_run_item_dependencies import setup, finish as complete
from src.application.orchestration.redis_execution_dispatcher import RedisExecutionDispatcher
from src.application.test_runs.plan_mapping import build_plan_run, json_digest
from src.application.test_runs.plan_run_service import CasePlanRunService
from src.application.test_suites.suite_store import InMemoryTestSuiteStore, PostgresTestSuiteStore
from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.redis_task_worker import RedisTaskWorker
from src.schemas.case_planning import CasePlanningRequest, CasePlanRunRequest, case_plan_json
from src.schemas.case_management import TestCaseVersionCreateRequest as VersionRequest
from src.application.test_runs.run_service import TestRunService as RunService
from src.schemas.run_management import (RegressionRunCreateRequest, RunPlanRevisionRequest,
    RunItemCompleteRequest, RunItemCompletion, RunItemLeaseRequest)
from src.application.test_runs.agent_regression_service import AgentRegressionService
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.api.routes.case_plans import router as plan_router
from src.api.routes.run_management import router as run_router
from src.registry.modes import ModeRegistry
from tests.live_postgres_config import LivePostgresTestConfig


LIVE = pytest.param(True, marks=pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires isolated real PostgreSQL/MySQL/RustFS"))


def recorded_failure(**actual):
    # Reuse the public regression-context sample, with synthetic audit markers.
    check = {"id": "verification-1", "verifier": "http_status", "status": "failed",
        "summary": "expected 200, got 500; dump C:/private/verify.json",
        "assertion_count": 1, "failed_count": 1, "metadata": {"internal_path": "C:/private/verification.json"},
        "evidence": [{"label": "raw-only"}]}
    return RunItemCompletion(status="failed", summary="HTTP 500 secret=fixture-only",
        error_message="rustfs://private-bucket/internal-key", verification_ids=[check["id"]],
        actual={**actual, "verification_results": [check, dict(check), {**check, "id": "unlinked"}]},
        payload_hash="a" * 64)


def assert_public_result(value):
    assert value["summary"] == "HTTP 500 secret=[REDACTED]"
    assert value["error_message"] == "Internal location redacted"
    assert value["verification_results"] == [{"id": "verification-1", "verifier": "http_status",
        "status": "failed", "summary": "Verification details redacted", "assertion_count": 1,
        "passed_count": 0, "failed_count": 1, "created_at": None}]


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_public_plan_launch_validates_sources_and_replays_committed_run(tmp_path, live, monkeypatch):
    async with planned(tmp_path, live) as (env, store, suites, creator, plan, now, table):
        creator._modes = ModeRegistry()
        async def missing_session(session_id):
            return None
        creator._sessions = SimpleNamespace(get_session=missing_session)
        creator._outbox_table, creator._stream = table or "fixture_outbox", "isolated:plan-runs"
        app = FastAPI()
        app.state.case_planning_service, app.state.case_plan_run_service = env.service, creator
        app.include_router(plan_router, prefix="/api/v1")
        path = f"/api/v1/projects/{plan.project_id}/case-plans/{plan.id}/runs"
        payload = {"creation_key": "public-launch", "mode_key": "code_review"}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://plans") as client:
            denied = await client.post(path.replace(plan.project_id, str(uuid4())), json=payload)
            assert denied.status_code == 404, denied.text
            injected = await client.post(path, json={**payload, "plan_snapshot": plan.model_dump(mode="json")})
            assert injected.status_code == 422, injected.text
            for invalid in [{"mode_key": "unknown"}, {"mode_key": "default"}, {"session_id": "foreign"}]:
                denied = await client.post(path, json={**payload, **invalid})
                assert denied.status_code == 409, denied.text
            creator._outbox_table = creator._stream = None
            unavailable = await client.post(path, json=payload)
            assert unavailable.status_code == 503, unavailable.text
            creator._outbox_table, creator._stream = table or "fixture_outbox", "isolated:plan-runs"
            # Commit succeeded, but its acknowledgement was lost in the actual store caller.
            persist = store.create_planned_run
            async def lost_ack(*args, **kwargs):
                await persist(*args, **kwargs)
                raise RuntimeError("controlled lost acknowledgement after committed plan run")
            monkeypatch.setattr(store, "create_planned_run", lost_ack)
            lost = await client.post(path, json=payload)
            assert lost.status_code == 503 and "相同" in lost.json()["detail"], lost.text
            monkeypatch.setattr(store, "create_planned_run", persist)
            # An existing run must remain queryable through the same request even if dispatch is disabled.
            creator._outbox_table = creator._stream = None
            replay = await client.post(path, json=payload)
            assert replay.status_code == 201, replay.text
            detail = replay.json()
            assert detail["run"]["mode_key"] == "code_review"
            assert detail["run"]["execution_strategy"] == "agent"
            assert len(detail["items"]) == 4
            snapshot = detail["run"]["plan_snapshot"]
            assert snapshot["plan"]["id"] == plan.id
            conflict = await client.post(path, json={**payload, "mode_key": "api_testing"})
            assert conflict.status_code == 409, conflict.text
            if table:
                with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) AS n FROM {table}")
                    assert cur.fetchone()["n"] == 1
            creator._outbox_table, creator._stream = table or "fixture_outbox", "isolated:plan-runs"
            fresh = await client.post(path, json={**payload, "creation_key": "explicit-new-launch"})
            assert fresh.status_code == 201 and fresh.json()["run"]["id"] != detail["run"]["id"], fresh.text
            if table:
                with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) AS n FROM {table}")
                    assert cur.fetchone()["n"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_agent_regression_keeps_strategy_and_rebuilds_only_needed_execution_chain(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, creator, plan, now, table):
        parent = await creator.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="parent", mode_key="api_testing"))
        initial = await store.claim_items(run_id=parent.run.id, worker_id="parent", limit=20, lease_seconds=60, now=now)
        for claim in initial:
            await complete(store, claim, now, {"case_output": {"body": {"order.id": "old-parent-id"}}})
        left = (await store.claim_items(run_id=parent.run.id, worker_id="parent", limit=20, lease_seconds=60, now=now))[0]
        await complete(store, left, now, {"preparations": {"seed": {"status": "passed", "output": {"id": "old-shared-id"}}}})
        right = (await store.claim_items(run_id=parent.run.id, worker_id="parent", limit=20, lease_seconds=60, now=now))[0]
        await store.start_item(right[0].id, right[1].lease_token, now)
        failed = await store.complete_item(right[0].id, right[1].lease_token,
            recorded_failure(case_output={"verified": False}), now)
        original = await store.get_run(parent.run.id)
        changed_projection = original.run.model_copy(deep=True)
        changed_projection.plan_snapshot.plan.request.runtime_context["revision_probe"] = "new projection"
        changed_projection.plan_snapshot.plan.id = str(uuid4())
        replace_owned_run(env, store, changed_projection, live)
        source_context = await store.get_result_execution_contexts(parent.run.id, [failed.id])
        assert source_context[failed.id].run.plan_snapshot == original.run.plan_snapshot
        runs = RunService(store=store, project_service=env.projects, suite_service=None, test_case_service=env.cases)
        runs.set_agent_regression_service(AgentRegressionService(plan_store=env.store,
            plan_run_service=creator, planning_service=env.service, run_store=store))
        regression = await runs.create_regression(parent.run.id, RegressionRunCreateRequest(result_ids=[failed.id]))
        assert regression.run.execution_strategy == "agent"
        assert regression.run.parent_run_id == parent.run.id
        by_key = {entry.plan_item_key: entry for entry in regression.items}
        assert set(by_key) == {"create", "right"}
        snapshot = regression.run.plan_snapshot
        assert_public_result(snapshot.plan.rounds[0]["failures"][0])
        public = await runs.get_regression_context(failed.id)
        assert_public_result({**public.model_dump(mode="json"),
            "verification_results": [value.model_dump(mode="json") for value in public.verifications]})
        assert (await store.get_result(failed.id)).actual == recorded_failure(case_output={"verified": False}).actual
        assert snapshot.owners["seed"] == snapshot.owners["cleanup"] == "right"
        assert {entry.key for entry in snapshot.plan.decision.items} == {"create", "seed", "right", "cleanup"}
        assert by_key["right"].regression_source_result_id == failed.id
        assert by_key["right"].dependencies[0].item_id == by_key["create"].id
        assert "old-parent-id" not in snapshot.model_dump_json()
        assert "old-shared-id" not in snapshot.model_dump_json()
        assert (await store.get_run(parent.run.id)).run == changed_projection
        claims = await store.claim_items(run_id=regression.run.id, worker_id="regression", limit=20, lease_seconds=60, now=now)
        assert [entry.plan_item_key for entry, _ in claims] == ["create"]
        await complete(store, claims[0], now, {"case_output": {"body": {"order.id": "new-run-id"}}})
        claims = await store.claim_items(run_id=regression.run.id, worker_id="regression", limit=20, lease_seconds=60, now=now)
        assert [entry.plan_item_key for entry, _ in claims] == ["right"]
        context = build_agent_case_context(await store.get_run(regression.run.id), claims[0][0],
            await env.cases.get_version(claims[0][0].case_version_id))
        assert context.steps[0].item.key == "seed"
        assert context.steps[0].inputs["id"].value == "new-run-id"
        result = await complete(store, claims[0], now, {"case_output": {"verified": True},
            "preparations": {"seed": {"status": "passed", "output": {"id": "new-seed-id"}},
                             "cleanup": {"status": "passed", "output": {}}}})
        assert result.regression_source_result_id == failed.id
        assert (await store.get_run(regression.run.id)).run.status == "completed"
        assert not await store.claim_items(run_id=regression.run.id, worker_id="terminal", limit=20, lease_seconds=60, now=now)
        if table:
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload FROM {table}")
                assert {row["payload"]["run_id"] for row in cur.fetchall()} == {parent.run.id, regression.run.id}


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_agent_regression_new_version_replans_and_keeps_other_selected_old_version(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, creator, plan, now, table):
        parent = await creator.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="version-parent", mode_key="api_testing"))
        initial = await store.claim_items(run_id=parent.run.id, worker_id="parent", limit=20, lease_seconds=60, now=now)
        for claim in initial:
            await complete(store, claim, now, {"case_output": {"body": {"order.id": "old-parent-id"}}})
        failures = []
        for _ in range(2):
            claim = (await store.claim_items(run_id=parent.run.id, worker_id="parent", limit=20, lease_seconds=60, now=now))[0]
            await store.start_item(claim[0].id, claim[1].lease_token, now)
            failures.append(await store.complete_item(claim[0].id, claim[1].lease_token,
                recorded_failure(preparations={"seed": {"status": "passed", "output": {"id": "old-seed-id"}}}), now))
        selected = {entry.key: entry for entry in plan.decision.items if entry.key in {"left", "right"}}
        new_versions = {}
        for key, node in selected.items():
            new_versions[key] = await env.cases.create_version(node.case_id,
                VersionRequest(content_json={"objective": "新输出绑定", "steps": [{"action": "使用新的标识字段"}]},
                    source_refs=[{"source_type": "manual", "source_id": "version-change"}],
                    model_key="manual", prompt_version="manual", skill_versions={"manual": "v1"}))
            await env.cases.submit_review(node.case_id)
            await env.cases.activate(node.case_id)

        def changed(context):
            assert "回归目标" in context["validation_feedback"]["error"]
            assert context["constraints"]["required_case_versions"] == {
                selected["left"].case_id: selected["left"].case_version_id,
                selected["right"].case_id: new_versions["right"].id}
            refs = [e["id"] for e in context["evidence"] if e["kind"] == "case"]
            return finish({"key": "fresh", "kind": "prepare", "instructions": {"operation": "依据新版本创建本次数据"},
                "reason": "新版本需要新标识", "evidence_ids": refs},
                item(context, "item-1", key="left", depends_on=["fresh"],
                    input_bindings={"id": {"source_item": "fresh", "output_path_tokens": ["new.id"]}}),
                item(context, "item-2", key="revised", depends_on=["fresh"],
                    input_bindings={"id": {"source_item": "fresh", "output_path_tokens": ["new.id"]}}))
        model = SequenceModel(finish(), changed)
        env.service._models = model
        runs = RunService(store=store, project_service=env.projects, suite_service=None, test_case_service=env.cases)
        runs.set_agent_regression_service(AgentRegressionService(plan_store=env.store,
            plan_run_service=creator, planning_service=env.service, run_store=store))
        original = await store.get_run(parent.run.id)
        detail = await runs.create_regression(parent.run.id, RegressionRunCreateRequest(
            result_ids=[entry.id for entry in failures], version_overrides={selected["right"].case_id: new_versions["right"].id}))
        assert len(model.requests) == 2
        for request in model.requests:
            scope = json.loads(request.messages[0]["content"])["constraints"]["regression"]
            assert {row["result_id"] for row in scope["failures"]} == {entry.id for entry in failures}
            for row in scope["failures"]:
                assert_public_result(row)
        by_key = {entry.plan_item_key: entry for entry in detail.items}
        assert by_key["left"].case_version_id == selected["left"].case_version_id != new_versions["left"].id
        assert by_key["revised"].case_version_id == new_versions["right"].id
        binding = next(node for node in detail.run.plan_snapshot.plan.decision.items if node.key == "revised").input_bindings["id"]
        assert binding.path_tokens == ["new.id"]
        assert await store.get_run(parent.run.id) == original


def fixture_plan(context):
    refs = [e["id"] for e in context["evidence"] if e["kind"] == "case"]
    return finish(
        item(context, "item-0", key="create", kind="dependency"),
        {"key": "seed", "kind": "prepare", "instructions": {"operation": "按正式依据准备测试数据", "output": {"id": "实际ID"}},
         "reason": "为两个正式目标提供同一份数据", "evidence_ids": refs[:1], "depends_on": ["create"],
         "input_bindings": {"id": {"source_item": "create", "output_path_tokens": ["body", "order.id"]}}},
        item(context, "item-1", key="left", depends_on=["seed"],
             input_bindings={"id": {"source_item": "seed", "output_path_tokens": ["id"]}}),
        item(context, "item-2", key="right", depends_on=["seed"],
             input_bindings={"id": {"source_item": "seed", "output_path_tokens": ["id"]}}),
        item(context, "item-3", key="independent"),
        {"key": "cleanup", "kind": "prepare", "instructions": {"operation": "删除本次共享数据"},
         "reason": "两个目标均完成消费之后清理", "evidence_ids": refs[:1], "depends_on": ["left", "right"],
         "input_bindings": {"id": {"source_item": "seed", "output_path_tokens": ["id"]}}})


@asynccontextmanager
async def planned(tmp_path, live=False):
    async with setup(tmp_path, live) as (env, store, fixture_run, _, now):
        # Retrieve the formal project from the actual fixture cases.
        project = await env.projects.get(fixture_run.project_id)
        env.service._models = SequenceModel(fixture_plan)
        plan = await env.service.create(project.id, CasePlanningRequest(objective="验证两个目标及独立目标"))
        assert plan.status == "planned", plan.summary
        suite_store = PostgresTestSuiteStore(env.settings) if live else InMemoryTestSuiteStore()
        table = None
        revision_table = None
        if live:
            table = "up_pr_ob_" + uuid4().hex[:12]
            env.settings.database.postgres_task_outbox_table = table
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s) AS existing", (table,))
                assert cur.fetchone()["existing"] is None
            await PostgresTaskOutbox(env.settings).initialize()
            await store.initialize_plan_revision_storage()
            revision_table = store._plan_revision_table
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT to_regclass(%s) AS existing", (revision_table,))
                assert cur.fetchone()["existing"] is not None
        service = CasePlanRunService(run_store=store, suite_store=suite_store, plan_store=env.store,
            case_service=env.cases, project_service=env.projects,
            outbox_table=table, dispatch_stream="isolated:plan-runs" if table else None)
        try:
            yield env, store, suite_store, service, plan, now, table
        finally:
            if table or revision_table:
                with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                    if revision_table:
                        cur.execute(f"DROP TABLE {revision_table}")
                    if table:
                        cur.execute(f'DROP TABLE "{table}"')


async def make_revision_candidate(env, project_id):
    def revised_candidate(context):
        return finish(
            item(context, "item-0", key="create", kind="dependency"),
            item(context, "item-1", key="left", depends_on=["create"]),
            item(context, "item-3", key="independent"),
            item(context, "item-4", key="extra"),
        )

    env.service._models = SequenceModel(revised_candidate)
    return await env.service.create(project_id,
        CasePlanningRequest(objective="补入必要独立检查并移除过时目标"))


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_run_plan_revision_rebases_unclaimed_items_and_preserves_attempts(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, creator, plan, now, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="revision-execution", mode_key="api_testing"))
        claims = await store.claim_items(run_id=started.run.id, worker_id="before-revision",
            limit=2, lease_seconds=60, now=now)
        claimed_by_key = {item.plan_item_key: (item, attempt) for item, attempt in claims}
        assert set(claimed_by_key) == {"create", "independent"}
        create_item, create_attempt = claimed_by_key["create"]
        await store.start_item(create_item.id, create_attempt.lease_token, now)
        await store.save_checkpoint(create_item.id, create_attempt.lease_token, "before-plan-revision",
            {"progress": "already-started"}, 1, now)

        candidate = await make_revision_candidate(env, plan.project_id)
        assert candidate.status == "planned", candidate.summary
        payload = RunPlanRevisionRequest(expected_revision=0, idempotency_key="revise-001",
            plan_id=candidate.id, reason="根据本轮目标调整未领取项")
        frozen_suite = await suites.get(started.run.suite_id)
        revision = await creator.revise(plan.project_id, started.run.id, payload)
        detail = await store.get_run(started.run.id)
        assert detail.run.plan_revision == revision.revision == 1
        assert detail.run.plan_snapshot.plan.id == candidate.id
        assert revision.added_item_ids and len(revision.added_item_ids) == 1
        old_right = next(entry for entry in detail.items if entry.plan_item_key == "right")
        assert old_right.status == "cancelled" and old_right.result_id is None
        assert detail.run.stats.total == 5 and detail.run.stats.cancelled == 1
        assert {node.key for node in detail.run.plan_snapshot.plan.decision.items
            if node.kind != "prepare"} == {"create", "left", "independent", "extra"}
        assert await suites.get(started.run.suite_id) == frozen_suite

        latest_attempt = await store.get_latest_attempt(create_item.id)
        assert latest_attempt.checkpoint_payload == {"progress": "already-started"}
        fixed = await store.get_execution_detail(started.run.id, create_item.id, create_attempt.id)
        assert fixed.run.plan_snapshot.plan.id == plan.id
        version = await env.cases.get_version(create_item.case_version_id)
        assert build_agent_case_context(fixed, create_item, version).plan_id == plan.id

        next_claims = await store.claim_items(run_id=started.run.id, worker_id="after-revision",
            limit=10, lease_seconds=60, now=now)
        assert [entry.plan_item_key for entry, _ in next_claims] == ["extra"]
        replays = await asyncio.gather(*[
            creator.revise(plan.project_id, started.run.id, payload) for _ in range(2)
        ])
        assert replays == [revision, revision]
        assert await store.list_plan_revisions(started.run.id) == [revision]
        with pytest.raises(ValueError, match="幂等键"):
            await creator.revise(plan.project_id, started.run.id,
                payload.model_copy(update={"reason": "不同的修订请求"}))
        with pytest.raises(ValueError, match="版本已变化"):
            await creator.revise(plan.project_id, started.run.id,
                payload.model_copy(update={"expected_revision": 0, "idempotency_key": "revise-stale"}))

        app = FastAPI()
        app.state.case_plan_run_service = creator
        app.include_router(run_router, prefix="/api/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runs") as client:
            history = await client.get(f"/api/v1/projects/{plan.project_id}/runs/{started.run.id}/plan-revisions")
            assert history.status_code == 200 and history.json()[0]["revision"] == 1
            replay = await client.post(f"/api/v1/projects/{plan.project_id}/runs/{started.run.id}/plan-revisions",
                json=payload.model_dump(mode="json"))
            assert replay.status_code == 200 and replay.json()["revision"] == 1
            foreign = await client.get(f"/api/v1/projects/{uuid4()}/runs/{started.run.id}/plan-revisions")
            assert foreign.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_plan_revision_persists_queue_order_for_run_detail_and_claim(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, _, creator, plan, now, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="revision-queue-order", mode_key="api_testing"))
        candidate = await make_revision_candidate(env, plan.project_id)
        _, _, candidate_items = build_plan_run(candidate,
            CasePlanRunRequest(creation_key=started.run.creation_key, mode_key=started.run.mode_key,
                session_id=started.run.session_id), now=now, created_by=started.run.created_by,
            regression=started.run.plan_snapshot.regression,
            dependency_mapping_version=started.run.plan_snapshot.dependency_mapping_version)
        revision = await creator.revise(plan.project_id, started.run.id,
            RunPlanRevisionRequest(expected_revision=0, idempotency_key="queue-order-revision",
                plan_id=candidate.id, reason="确保持久队列顺序与候选计划一致"))
        assert revision.revision == 1

        detail = await store.get_run(started.run.id)
        if live:
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT count(*) AS mismatches FROM {store._item_table} "
                    "WHERE run_id=%s AND position <> (record->>'position')::integer", (started.run.id,))
                assert cur.fetchone()["mismatches"] == 0
        assert [item.plan_item_key for item in detail.items] == [
            item.plan_item_key for item in candidate_items
        ] + ["right"]
        claimed = await store.claim_items(run_id=started.run.id, worker_id="after-order-revision",
            limit=10, lease_seconds=60, now=now)
        assert [item.plan_item_key for item, _ in claimed] == [
            item.plan_item_key for item in candidate_items if not item.dependencies
        ]


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1"
    or not LivePostgresTestConfig().run_live_postgres_tests,
    reason="requires isolated real PostgreSQL/MySQL/RustFS and Redis")
async def test_revised_run_item_is_consumed_after_real_redis_defer_and_xautoclaim(tmp_path):
    async with planned(tmp_path, True) as (env, store, suites, creator, plan, now, _):
        suffix = uuid4().hex
        stream = f"qa:test:plan-revision:{suffix}"
        queue = RedisTaskQueue(get_settings().database.redis_url, stream=stream,
            group=f"plan-revision-{suffix}")
        try:
            await queue.connect()
            creator._stream = stream
            runs = RunService(store=store, project_service=env.projects, suite_service=suites,
                test_case_service=env.cases)
            started = await creator.create(plan.project_id, plan.id,
                CasePlanRunRequest(creation_key="revision-redis-continuation", mode_key="api_testing"))
            [(blocked_item, blocked_attempt)] = await store.claim_items(run_id=started.run.id,
                worker_id="held-prerequisite", limit=1, lease_seconds=600, now=now)
            assert blocked_item.plan_item_key == "create"

            class ControlledExecution:
                def __init__(self):
                    self.item_ids = []

                async def execute_item(self, run_item_id, request):
                    await runs.start_item(run_item_id,
                        RunItemLeaseRequest(lease_token=request.lease_token))
                    await runs.complete_item(run_item_id, RunItemCompleteRequest(
                        lease_token=request.lease_token, status="passed",
                        summary="受控 Worker 完成 RunItem", actual={"worker_result": "passed"}))
                    self.item_ids.append(run_item_id)

            execution = ControlledExecution()
            dispatcher = RedisExecutionDispatcher(queue=queue, test_run_service=runs,
                execution_service=execution)
            outbox = PostgresTaskOutbox(env.settings)
            assert await outbox.relay_once(queue) == 1

            async def handle(task, *, worker_id):
                await dispatcher.handle(task, worker_id=worker_id)

            first_worker = RedisTaskWorker(queue, consumer="run-worker-first", handler=lambda task:
                handle(task, worker_id="run-worker-first"), block_ms=0, reclaim_idle_ms=50,
                retry_base_ms=25, retry_max_ms=100)
            assert await first_worker.run_once() == 0
            pending = await queue.pending()
            assert len(pending) == 1 and pending[0]["consumer"] == "run-worker-first"
            assert len(execution.item_ids) == 1

            candidate = await make_revision_candidate(env, plan.project_id)
            revision = await creator.revise(plan.project_id, started.run.id,
                RunPlanRevisionRequest(expected_revision=0, idempotency_key="redis-revision-1",
                    plan_id=candidate.id, reason="验证新 RunItem 可由原派发继续执行"))
            extra_id = revision.added_item_ids[0]
            await asyncio.sleep(0.09)
            second_worker = RedisTaskWorker(queue, consumer="run-worker-after-revision", handler=lambda task:
                handle(task, worker_id="run-worker-after-revision"), block_ms=0, reclaim_idle_ms=50,
                retry_base_ms=25, retry_max_ms=100)
            assert await second_worker.run_once() == 0
            pending = await queue.pending()
            assert len(pending) == 1 and pending[0]["consumer"] == "run-worker-after-revision"
            assert execution.item_ids.count(extra_id) == 1

            await runs.start_item(blocked_item.id,
                RunItemLeaseRequest(lease_token=blocked_attempt.lease_token))
            await runs.complete_item(blocked_item.id, RunItemCompleteRequest(
                lease_token=blocked_attempt.lease_token, status="passed",
                summary="解除受控前置", actual={"worker_result": "passed"}))
            await asyncio.sleep(0.09)
            final_worker = RedisTaskWorker(queue, consumer="run-worker-final", handler=lambda task:
                handle(task, worker_id="run-worker-final"), block_ms=0, reclaim_idle_ms=50,
                retry_base_ms=25, retry_max_ms=100)
            assert await final_worker.run_once() == 1
            assert not await queue.pending()

            final = await store.get_run(started.run.id)
            assert final.run.status == "completed"
            assert final.run.stats.passed == 4 and final.run.stats.cancelled == 1
            assert len(execution.item_ids) == 3 and execution.item_ids.count(extra_id) == 1
            assert len(final.results) == 4
        finally:
            await queue._client.delete(stream, f"{stream}:dead_letter")
            await queue.close()


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires isolated real PostgreSQL/MySQL/RustFS")
async def test_run_plan_revision_rolls_back_items_archive_and_history_together(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, _, creator, plan, now, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="revision-rollback", mode_key="api_testing"))
        candidate = await make_revision_candidate(env, plan.project_id)
        before = await store.get_run(started.run.id)
        payload = RunPlanRevisionRequest(expected_revision=0, idempotency_key="rollback-revision",
            plan_id=candidate.id, reason="原子回滚测试")
        original_write_run = store._write_run

        def fail_after_item_projection(cur, run):
            raise RuntimeError("controlled failure after RunItem writes")

        monkeypatch.setattr(store, "_write_run", fail_after_item_projection)
        with pytest.raises(RuntimeError, match="controlled failure"):
            await creator.revise(plan.project_id, started.run.id, payload)
        monkeypatch.setattr(store, "_write_run", original_write_run)
        after = await store.get_run(started.run.id)
        assert after == before
        assert await store.list_plan_revisions(started.run.id) == []
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT plan_snapshots FROM {store._run_table} WHERE id=%s", (started.run.id,))
            assert len(cur.fetchone()["plan_snapshots"]) == 1


REVISION_WRITER_CODE = r'''
import asyncio
import json
import sys
from datetime import datetime
from src.application.test_runs.run_store import PostgresTestRunStore
from src.core.config import get_settings
from src.schemas.run_management import RunPlanRevisionRequest, TestRunItemRecord, TestRunRecord

async def main():
    with open(sys.argv[1], encoding="utf-8") as source:
        payload = json.load(source)
    store = PostgresTestRunStore(get_settings())
    await store.revise_plan(
        run_id=payload["run_id"],
        request=RunPlanRevisionRequest.model_validate(payload["request"]),
        request_sha256=payload["request_sha256"],
        candidate_run=TestRunRecord.model_validate(payload["candidate_run"]),
        candidate_items=[TestRunItemRecord.model_validate(item) for item in payload["candidate_items"]],
        now=datetime.fromisoformat(payload["now"]),
    )
    if payload["hold_after_commit"]:
        print("COMMITTED", flush=True)
        sys.stdin.readline()

asyncio.run(main())
'''


def _start_revision_writer(tmp_path, settings, payload):
    # This existing helper's module imports test_agent_case_assessment, which
    # imports this test module; defer it until test execution to avoid a cycle.
    from test_execution_worker_cli import child_environment

    payload_path = tmp_path / "revision-process-payload.json"
    payload_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-X", "utf8", "-u", "-c", REVISION_WRITER_CODE, str(payload_path)],
        cwd=Path(__file__).resolve().parents[1], env=child_environment(settings),
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, encoding="utf-8",
        creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
    )


async def _wait_for_blocked_revision_insert(settings, blocker_pid, revision_table, process):
    def blocked_processes():
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT pid, query FROM pg_stat_activity WHERE datname=current_database() "
                "AND pid <> pg_backend_pid() AND %s=ANY(pg_blocking_pids(pid)) AND state='active'",
                (blocker_pid,))
            return [dict(row) for row in cur.fetchall() or []]

    needle = f"insert into {revision_table}".replace('"', "").lower()
    deadline = monotonic() + 20
    while monotonic() < deadline:
        if process.poll() is not None:
            raise AssertionError("revision writer exited before reaching the transaction commit boundary")
        rows = await asyncio.to_thread(blocked_processes)
        for row in rows:
            if needle in str(row["query"]).replace('"', "").lower():
                return int(row["pid"])
        await asyncio.sleep(0.05)
    raise AssertionError("PostgreSQL did not observe revision INSERT blocked before commit")


async def _wait_for_postgres_backend_exit(settings, backend_pid):
    def backend_alive():
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_stat_activity WHERE pid=%s", (backend_pid,))
            return cur.fetchone() is not None

    deadline = monotonic() + 20
    while monotonic() < deadline:
        if not await asyncio.to_thread(backend_alive):
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"PostgreSQL backend {backend_pid} remained after its owning process was killed")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires isolated real PostgreSQL/MySQL/RustFS and an owned subprocess")
async def test_run_plan_revision_process_loss_is_atomic_and_idempotent(tmp_path, boundary):
    async with planned(tmp_path, True) as (env, store, suites, creator, plan, _, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key=f"revision-process-{boundary}", mode_key="api_testing"))
        candidate = await make_revision_candidate(env, plan.project_id)
        run = (await store.get_run(started.run.id)).run
        candidate_plan = await env.store.get(plan.project_id, candidate.id)
        assert candidate_plan is not None
        request = RunPlanRevisionRequest(expected_revision=0,
            idempotency_key=f"process-loss-{boundary}", plan_id=candidate.id,
            reason="验证计划修订提交边界的进程恢复")
        now = datetime.now(timezone.utc)
        _, candidate_run, candidate_items = build_plan_run(
            candidate_plan,
            CasePlanRunRequest(creation_key=run.creation_key, mode_key=run.mode_key, session_id=run.session_id),
            now=now, created_by=run.created_by, regression=run.plan_snapshot.regression,
            dependency_mapping_version=run.plan_snapshot.dependency_mapping_version,
        )
        request_sha256 = json_digest({
            "run_id": started.run.id,
            "expected_revision": request.expected_revision,
            "candidate_plan_id": candidate_plan.id,
            "candidate_plan_sha256": json_digest(case_plan_json(candidate_plan)),
            "reason": request.reason,
        })
        payload = {
            "run_id": started.run.id,
            "request": request.model_dump(mode="json"),
            "request_sha256": request_sha256,
            "candidate_run": candidate_run.model_dump(mode="json"),
            "candidate_items": [item.model_dump(mode="json") for item in candidate_items],
            "now": now.isoformat(),
            "hold_after_commit": boundary == "after_commit",
        }
        process = None
        frozen_suite = await suites.get(started.run.suite_id)
        try:
            if boundary == "before_commit":
                revision_table = store._plan_revision_table
                with postgres_connect(env.settings) as blocker, blocker.cursor() as cur:
                    cur.execute(f"LOCK TABLE {revision_table} IN SHARE MODE")
                    cur.execute("SELECT pg_backend_pid() AS pid")
                    blocker_pid = int(cur.fetchone()["pid"])
                    process = _start_revision_writer(tmp_path, env.settings, payload)
                    backend_pid = await _wait_for_blocked_revision_insert(
                        env.settings, blocker_pid, revision_table, process)

                    # The writer has updated RunItem/Run rows inside its open
                    # transaction, but another connection must still see V0.
                    visible = await store.get_run(started.run.id)
                    assert visible.run.plan_revision == 0
                    assert visible.run.plan_snapshot.plan.id == plan.id
                    assert len(visible.items) == 4
                    assert await store.list_plan_revisions(started.run.id) == []

                    process.kill()
                    stdout, stderr = await asyncio.to_thread(process.communicate, timeout=10)
                    assert process.returncode != 0 and stdout == "" and stderr == "", (process.returncode, stdout, stderr)
                    # On the Windows test host, terminating a TCP client does
                    # not promptly wake a PostgreSQL backend blocked on a
                    # heavyweight relation lock. Terminate the exact observed
                    # owned backend so PostgreSQL aborts its open transaction.
                    with postgres_connect(env.settings) as terminator, terminator.cursor() as terminate_cur:
                        terminate_cur.execute("SELECT pg_terminate_backend(%s) AS terminated", (backend_pid,))
                        assert terminate_cur.fetchone()["terminated"] is True
                    await _wait_for_postgres_backend_exit(env.settings, backend_pid)
            else:
                process = _start_revision_writer(tmp_path, env.settings, payload)
                marker = await asyncio.wait_for(asyncio.to_thread(process.stdout.readline), timeout=20)
                assert marker.strip() == "COMMITTED", marker
                committed = await store.get_run(started.run.id)
                assert committed.run.plan_revision == 1
                assert committed.run.plan_snapshot.plan.id == candidate.id
                assert len(await store.list_plan_revisions(started.run.id)) == 1
                process.kill()
                stdout, stderr = await asyncio.to_thread(process.communicate, timeout=10)
                assert process.returncode != 0 and stdout == "" and stderr == "", (process.returncode, stdout, stderr)
        finally:
            if process is not None and process.poll() is None:
                process.kill()
                await asyncio.to_thread(process.communicate, timeout=10)

        after_loss = await store.get_run(started.run.id)
        if boundary == "before_commit":
            assert after_loss.run.plan_revision == 0
            assert after_loss.run.plan_snapshot.plan.id == plan.id
            assert len(after_loss.items) == 4
            assert await store.list_plan_revisions(started.run.id) == []
        else:
            assert after_loss.run.plan_revision == 1
            assert after_loss.run.plan_snapshot.plan.id == candidate.id
            assert len(after_loss.items) == 5
            assert len(await store.list_plan_revisions(started.run.id)) == 1
        assert after_loss.attempts == [] and after_loss.results == []

        # Replay through the public endpoint: pre-commit loss creates one
        # revision; post-commit loss returns the committed one by idempotency key.
        app = FastAPI()
        app.state.case_plan_run_service = creator
        app.include_router(run_router, prefix="/api/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runs") as client:
            path = f"/api/v1/projects/{plan.project_id}/runs/{started.run.id}/plan-revisions"
            replay = await client.post(path, json=request.model_dump(mode="json"))
            assert replay.status_code == 200, replay.text
            assert replay.json()["revision"] == 1
            assert replay.json()["idempotency_key"] == request.idempotency_key
            history = await client.get(path)
            assert history.status_code == 200 and len(history.json()) == 1

        final = await store.get_run(started.run.id)
        assert final.run.plan_revision == 1 and len(final.items) == 5
        assert len({item.id for item in final.items}) == 5
        assert len(final.attempts) == len(final.results) == 0
        assert await suites.get(started.run.suite_id) == frozen_suite
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT plan_snapshots FROM {store._run_table} WHERE id=%s", (started.run.id,))
            assert len(cur.fetchone()["plan_snapshots"]) == 2
            cur.execute(f"SELECT count(*) AS count FROM {store._item_table} WHERE run_id=%s", (started.run.id,))
            assert cur.fetchone()["count"] == 5
            cur.execute(f"SELECT count(*) AS count FROM {store._plan_revision_table} WHERE run_id=%s",
                (started.run.id,))
            assert cur.fetchone()["count"] == 1


async def wait_for_postgres_advisory_blocker(settings, waiting_pid, blocking_pid):
    deadline = monotonic() + 10
    while monotonic() < deadline:
        def observe():
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT pg_blocking_pids(pid) AS blockers, wait_event "
                    "FROM pg_stat_activity WHERE pid=%s", (waiting_pid,))
                return cur.fetchone()
        state = await asyncio.to_thread(observe)
        if state and blocking_pid in state["blockers"] and state["wait_event"] == "advisory":
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"PostgreSQL did not observe pid {waiting_pid} blocked by {blocking_pid}")


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires isolated real PostgreSQL/MySQL/RustFS")
async def test_real_revision_lock_serializes_claim_against_new_projection(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, _, creator, plan, now, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="revision-claim-race", mode_key="api_testing"))
        candidate = await make_revision_candidate(env, plan.project_id)
        payload = RunPlanRevisionRequest(expected_revision=0, idempotency_key="claim-race-revision",
            plan_id=candidate.id, reason="固定锁顺序验收")
        revision_locked, release_revision, claim_started = Event(), Event(), Event()
        actor_lock, actor_pids = Lock(), {}
        original_lock = store._lock_plan_projection

        def observed_lock(cur, run_id, *, exclusive=False):
            cur.execute("SELECT pg_backend_pid() AS pid")
            pid = int(cur.fetchone()["pid"])
            actor = "revision" if exclusive else "claim"
            with actor_lock:
                actor_pids[actor] = pid
            if exclusive:
                original_lock(cur, run_id, exclusive=True)
                revision_locked.set()
                if not release_revision.wait(10):
                    raise TimeoutError("revision lock test was not released")
            else:
                claim_started.set()
                original_lock(cur, run_id, exclusive=False)

        monkeypatch.setattr(store, "_lock_plan_projection", observed_lock)
        revision_task = asyncio.create_task(creator.revise(plan.project_id, started.run.id, payload))
        claim_task = None
        try:
            assert await asyncio.to_thread(revision_locked.wait, 10)
            claim_task = asyncio.create_task(store.claim_items(run_id=started.run.id,
                worker_id="after-revision", limit=10, lease_seconds=60, now=now))
            assert await asyncio.to_thread(claim_started.wait, 10)
            await wait_for_postgres_advisory_blocker(env.settings,
                actor_pids["claim"], actor_pids["revision"])
        finally:
            release_revision.set()
        revision = await revision_task
        claimed = await claim_task if claim_task else []
        assert revision.revision == 1
        assert {item.plan_item_key for item, _ in claimed} == {"create", "independent", "extra"}
        assert next(item for item in (await store.get_run(started.run.id)).items
            if item.plan_item_key == "left").status == "queued"


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires isolated real PostgreSQL/MySQL/RustFS")
async def test_real_revision_lock_serializes_run_cancellation(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, _, creator, plan, now, _):
        started = await creator.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="revision-cancel-race", mode_key="api_testing"))
        candidate = await make_revision_candidate(env, plan.project_id)
        payload = RunPlanRevisionRequest(expected_revision=0, idempotency_key="cancel-race-revision",
            plan_id=candidate.id, reason="取消协调验收")
        revision_locked, release_revision, cancel_started = Event(), Event(), Event()
        actor_lock, actor_pids = Lock(), {}
        original_lock = store._lock_plan_projection

        def observed_lock(cur, run_id, *, exclusive=False):
            cur.execute("SELECT pg_backend_pid() AS pid")
            pid = int(cur.fetchone()["pid"])
            actor = "revision" if exclusive else "cancel"
            with actor_lock:
                actor_pids[actor] = pid
            if exclusive:
                original_lock(cur, run_id, exclusive=True)
                revision_locked.set()
                if not release_revision.wait(10):
                    raise TimeoutError("revision lock test was not released")
            else:
                cancel_started.set()
                original_lock(cur, run_id, exclusive=False)

        monkeypatch.setattr(store, "_lock_plan_projection", observed_lock)
        revision_task = asyncio.create_task(creator.revise(plan.project_id, started.run.id, payload))
        cancel_task = None
        try:
            assert await asyncio.to_thread(revision_locked.wait, 10)
            cancel_task = asyncio.create_task(store.cancel_run(started.run.id, "controlled race", now))
            assert await asyncio.to_thread(cancel_started.wait, 10)
            await wait_for_postgres_advisory_blocker(env.settings,
                actor_pids["cancel"], actor_pids["revision"])
        finally:
            release_revision.set()
        revision = await revision_task
        cancelled = await cancel_task if cancel_task else None
        assert revision.revision == 1
        assert cancelled is not None and cancelled.run.status == "cancelled"
        assert cancelled.run.plan_revision == 1
        assert all(item.status == "cancelled" for item in cancelled.items)


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_frozen_plan_creates_only_formal_items_and_preserves_preparation_ownership(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, service, plan, now, table):
        request = CasePlanRunRequest(creation_key="first", mode_key="api_testing")
        detail = await service.create(plan.project_id, plan.id, request)
        assert detail.run.execution_strategy == "agent"
        snapshot = detail.run.plan_snapshot
        assert snapshot.plan == plan
        assert "DO-NOT-INJECT-TEMPLATE" not in snapshot.model_dump_json()
        assert snapshot.owners["seed"] == "left" and snapshot.preparation_phases["seed"] == "before"
        assert snapshot.owners["cleanup"] == "right" and snapshot.preparation_phases["cleanup"] == "after"
        by_key = {i.plan_item_key: i for i in detail.items}
        assert set(by_key) == {"create", "left", "right", "independent"}
        assert len((await suites.get(detail.run.suite_id)).items) == 4
        assert by_key["left"].dependencies[0].required_output_paths == [["case_output", "body", "order.id"]]
        assert by_key["right"].dependencies[0].item_id == by_key["left"].id
        assert by_key["right"].dependencies[0].completion_condition == "terminal"
        assert by_key["right"].dependencies[0].required_preparation_keys == ["seed"]
        assert by_key["right"].dependencies[0].required_output_paths == [["preparations", "seed", "output", "id"]]
        claims = await store.claim_items(run_id=detail.run.id, worker_id="one", limit=20, lease_seconds=60, now=now)
        assert {i.plan_item_key for i, _ in claims} == {"create", "independent"}
        for claim in claims:
            await complete(store, claim, now, {"case_output": {"body": {"order.id": "owned-id"}}})
        claims = await store.claim_items(run_id=detail.run.id, worker_id="two", limit=20, lease_seconds=60, now=now)
        assert [i.plan_item_key for i, _ in claims] == ["left"]
        await complete(store, claims[0], now, {"case_output": {"verified": True},
            "preparations": {"seed": {"status": "passed", "output": {"id": "shared-id"}}}})
        claims = await store.claim_items(run_id=detail.run.id, worker_id="three", limit=20, lease_seconds=60, now=now)
        assert [i.plan_item_key for i, _ in claims] == ["right"]
        await complete(store, claims[0], now, {"case_output": {"verified": True}, "preparations": {"cleanup": {"output": {}}}})
        terminal = await service.create(plan.project_id, plan.id, request)
        assert terminal.run.status == "completed" and len(terminal.results) == 4
        assert terminal.run.plan_snapshot == snapshot
        assert await store.claim_items(run_id=detail.run.id, worker_id="retry", limit=5, lease_seconds=60, now=now) == []
        if table:
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload FROM {table}")
                rows = cur.fetchall()
                assert len(rows) == 1 and rows[0]["payload"]["run_id"] == detail.run.id


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_concurrent_retries_create_one_suite_run_and_dispatch_intent(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, service, plan, now, table):
        request = CasePlanRunRequest(creation_key="concurrent", mode_key="ui_automation")
        details = await asyncio.wait_for(asyncio.gather(*[
            service.create(plan.project_id, plan.id, request) for _ in range(8)]), timeout=20)
        assert len({d.run.id for d in details}) == 1
        assert all(d.run.plan_snapshot == details[0].run.plan_snapshot for d in details)
        with pytest.raises(ValueError, match="创建请求"):
            await service.create(plan.project_id, plan.id, request.model_copy(update={"mode_key": "api_testing"}))
        if table:
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT count(*) AS n FROM {table}")
                assert cur.fetchone()["n"] == 1
                cur.execute(f"SELECT count(*) AS n FROM {env.settings.database.postgres_test_run_table}")
                assert cur.fetchone()["n"] == 1


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1", reason="requires actual PostgreSQL rollback")
async def test_suite_run_items_and_outbox_rollback_together(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, suites, service, plan, now, table):
        request = CasePlanRunRequest(creation_key="rollback", mode_key="api_testing")
        bundle, candidate, _ = build_plan_run(plan, request, now=now)
        insert = store._insert_run_and_items
        def fail_after_suite(cur, run, items):
            insert(cur, run, items)
            raise RuntimeError("fixture error after actual suite/run/item inserts")
        monkeypatch.setattr(store, "_insert_run_and_items", fail_after_suite)
        with pytest.raises(RuntimeError, match="fixture error"):
            await service.create(plan.project_id, plan.id, request)
        assert await store.get_run(candidate.id) is None
        assert await suites.get(bundle.suite.id) is None
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 0
        monkeypatch.setattr(store, "_insert_run_and_items", insert)
        assert (await service.create(plan.project_id, plan.id, request)).run.id == candidate.id


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_new_active_version_never_replaces_frozen_plan_version(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, service, plan, now, table):
        original = next(n for n in plan.decision.items if n.key == "left")
        created = await env.cases.create_version(original.case_id, VersionRequest(content_json={"objective": "改后的新行为"},
            source_refs=[{"source_type": "manual", "source_id": "new"}], model_key="manual", prompt_version="manual",
            skill_versions={"manual": "v1"}))
        await env.cases.submit_review(original.case_id)
        await env.cases.activate(original.case_id)
        detail = await service.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="frozen", mode_key="ui_automation"))
        frozen = next(i for i in detail.items if i.plan_item_key == "left")
        assert frozen.case_version_id == original.case_version_id
        assert frozen.case_version_id != created.id
        await env.cases.archive(original.case_id)
        with pytest.raises(ValueError, match="停用"):
            await service.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="archived", mode_key="api_testing"))
        replayed = await service.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="frozen", mode_key="ui_automation"))
        assert replayed.run.id == detail.run.id


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
@pytest.mark.parametrize("preparation_status", ["passed", "failed"])
async def test_formal_failure_does_not_invalidate_a_successful_shared_preparation(tmp_path, live, preparation_status):
    async with planned(tmp_path, live) as (env, store, suites, service, plan, now, table):
        detail = await service.create(plan.project_id, plan.id, CasePlanRunRequest(creation_key="separate-results", mode_key="api_testing"))
        initial = await store.claim_items(run_id=detail.run.id, worker_id="initial", limit=20, lease_seconds=60, now=now)
        for claim in initial:
            await complete(store, claim, now, {"case_output": {"body": {"order.id": "actual-id"}}})
        first = await store.claim_items(run_id=detail.run.id, worker_id="consumer-a", limit=20, lease_seconds=60, now=now)
        assert [i.plan_item_key for i, _ in first] == ["left"]
        await complete(store, first[0], now, {"case_output": {"assertion": "failed"},
            "preparations": {"seed": {"status": preparation_status, "output": {"id": "actual-id"}}}}, status="failed")
        second = await store.claim_items(run_id=detail.run.id, worker_id="consumer-b", limit=20, lease_seconds=60, now=now)
        if preparation_status == "passed":
            assert [i.plan_item_key for i, _ in second] == ["right"]
            await complete(store, second[0], now)
        else:
            assert not second
            result = next(r for r in (await store.get_run(detail.run.id)).results if r.status == "blocked")
            assert any(f["reason"] == "preparation_unsuccessful" for f in result.actual["dependency_failures"])
            from src.application.test_runs.plan_mapping import json_digest
            saved = await store.get_run(detail.run.id)
            attempt = next(entry for entry in saved.attempts if entry.id == result.attempt_id)
            assert attempt.plan_snapshot_identity.plan_id == plan.id
            assert attempt.plan_snapshot_identity.sha256 == json_digest(detail.run.plan_snapshot.model_dump(mode="json"))
            context = (await store.get_result_execution_contexts(detail.run.id, [result.id]))[result.id]
            assert context.run.plan_snapshot == detail.run.plan_snapshot
        saved = await store.get_run(detail.run.id)
        assert saved.run.stats.failed == 1 and saved.run.status == "completed"
        assert next(i for i in saved.items if i.plan_item_key == "independent").status == "passed"


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1", reason="requires actual transaction race checks")
async def test_archival_between_service_read_and_commit_is_rechecked_in_transaction(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, suites, service, plan, now, table):
        create = store.create_planned_run
        target = next(n for n in plan.decision.items if n.key == "left")
        async def archive_before_commit(*args, **kwargs):
            await env.cases.archive(target.case_id)
            return await create(*args, **kwargs)
        monkeypatch.setattr(store, "create_planned_run", archive_before_commit)
        request = CasePlanRunRequest(creation_key="race", mode_key="api_testing")
        bundle, run, _ = build_plan_run(plan, request, now=now)
        with pytest.raises(ValueError, match="停用"):
            await service.create(plan.project_id, plan.id, request)
        assert await store.get_run(run.id) is None and await suites.get(bundle.suite.id) is None


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1", reason="requires actual Outbox insertion failure")
async def test_outbox_write_failure_rolls_back_already_inserted_suite_and_run(tmp_path):
    async with planned(tmp_path, True) as (env, store, suites, service, plan, now, table):
        request = CasePlanRunRequest(creation_key="outbox-failure", mode_key="api_testing")
        bundle, run, _ = build_plan_run(plan, request, now=now)
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"ALTER TABLE {table} ADD CONSTRAINT injected_failure CHECK (stream <> 'isolated:plan-runs')")
        from psycopg.errors import CheckViolation
        from sqlalchemy.exc import IntegrityError
        with pytest.raises(IntegrityError) as failure:
            await service.create(plan.project_id, plan.id, request)
        assert isinstance(failure.value.orig, CheckViolation)
        assert await store.get_run(run.id) is None and await suites.get(bundle.suite.id) is None
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"ALTER TABLE {table} DROP CONSTRAINT injected_failure")
        assert (await service.create(plan.project_id, plan.id, request)).run.id == run.id


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_other_project_or_changed_mapping_cannot_create_a_run(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, suites, service, plan, now, table):
        from src.schemas.project import ProjectCreateRequest
        other = await env.projects.create(ProjectCreateRequest(project_key="other-run", name="其他项目"))
        request = CasePlanRunRequest(creation_key="scope", mode_key="api_testing")
        with pytest.raises(KeyError, match="固定计划不存在"):
            await service.create(other.id, plan.id, request)
        bundle, run, items = build_plan_run(plan, request, now=now)
        run.plan_snapshot.owners["seed"] = "right"
        with pytest.raises(ValueError, match="固定依据不一致"):
            await store.create_planned_run(bundle, run, items, suite_store=suites,
                outbox_table=table, event_key="not-published", stream="isolated:plan-runs" if table else None, payload={})
        assert await store.get_run(run.id) is None and await suites.get(bundle.suite.id) is None


def test_agent_plan_is_not_sent_to_the_legacy_mode_parameter_compiler():
    from test_case_execution_adapter import _fixture
    from src.application.test_runs.case_execution import CaseExecutionAdapter, CaseExecutionBlockedError
    case, version, run, item_record = _fixture()
    run.execution_strategy = "agent"
    def unexpected_resolver(key):
        raise AssertionError("new Agent strategy must not compile mode parameters")
    with pytest.raises(CaseExecutionBlockedError, match="Agent execution"):
        CaseExecutionAdapter(tool_resolver=unexpected_resolver).build_invocation(
            case=case, version=version, run=run, item=item_record)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1", reason="requires actual committed records")
async def test_lost_response_after_commit_replays_the_same_run_without_dispatching_again(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, suites, service, plan, now, table):
        create = store.create_planned_run
        async def lose_committed_response(*args, **kwargs):
            await create(*args, **kwargs)
            raise RuntimeError("fixture response lost after committed transaction")
        monkeypatch.setattr(store, "create_planned_run", lose_committed_response)
        request = CasePlanRunRequest(creation_key="lost-response", mode_key="api_testing")
        with pytest.raises(RuntimeError, match="response lost"):
            await service.create(plan.project_id, plan.id, request)
        bundle, expected, _ = build_plan_run(plan, request, now=now)
        assert await store.get_run(expected.id) is not None and await suites.get(bundle.suite.id) is not None
        recovered = await service.create(plan.project_id, plan.id, request)
        assert recovered.run.id == expected.id
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 1


def replace_owned_run(env, store, run, live):
    # Owned fixture data only: simulate the projection change that a future
    # revision writer must coordinate. This is not a production revision API.
    if live:
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            store._write_run(cur, run)
    else:
        store._runs[run.id] = run.model_copy(deep=True)


def replace_owned_archive(env, store, run_id, sha, value, live, *, remove=False):
    # Only mutate this fixture's original archive to exercise corruption/missing
    # evidence. Production state writers have no archive-replacement operation.
    import json
    if live:
        with postgres_connect(env.settings) as conn, conn.cursor() as cur:
            if remove:
                cur.execute(f"UPDATE {store._run_table} SET plan_snapshots=plan_snapshots-%s WHERE id=%s",
                    (sha, run_id))
            else:
                cur.execute(f"UPDATE {store._run_table} SET plan_snapshots=jsonb_set(plan_snapshots, %s, %s::jsonb) WHERE id=%s",
                    ([sha], json.dumps(value), run_id))
    elif remove:
        store._plan_snapshots[run_id].pop(sha, None)
    else:
        store._plan_snapshots[run_id][sha] = value


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
@pytest.mark.parametrize("fault", ["missing", "changed", "null"])
async def test_claimed_archive_corruption_never_falls_back_but_missing_current_can_match(tmp_path, live, fault):
    async with planned(tmp_path, live) as (env, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="archive-corruption", mode_key="api_testing"))
        item, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="original",
            limit=1, lease_seconds=60, now=now))[0]
        raw = detail.run.plan_snapshot.model_dump(mode="json")
        raw["plan"]["request"]["runtime_context"]["corrupt"] = "not original"
        replace_owned_archive(env, store, detail.run.id, attempt.plan_snapshot_identity.sha256,
            None if fault == "null" else raw, live, remove=fault == "missing")
        if fault == "missing":
            # Compatible old row: current still has the exact claim-time digest.
            assert (await store.get_execution_detail(detail.run.id, item.id, attempt.id)).run.plan_snapshot == detail.run.plan_snapshot
            changed = detail.run.model_copy(deep=True)
            changed.plan_snapshot.plan.request.runtime_context["later"] = "different revision"
            replace_owned_run(env, store, changed, live)
        with pytest.raises(ValueError, match="领取时固定的计划"):
            await store.start_item(item.id, attempt.lease_token, now)
        with pytest.raises(ValueError, match="领取时固定的计划"):
            await store.get_execution_detail(detail.run.id, item.id, attempt.id)
        assert (await store.get_latest_attempt(item.id)).status == "claimed"
        assert (await store.get_latest_attempt(item.id)).checkpoint_version == 0


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1", reason="requires actual committed records")
async def test_start_rechecks_claim_identity_after_environment_read_before_attempt_lock(tmp_path, monkeypatch):
    async with planned(tmp_path, True) as (env, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="archive-selection-race", mode_key="api_testing"))
        item, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="original",
            limit=1, lease_seconds=60, now=now))[0]

        def change_attempt_in_independent_transaction(cur, selected_run):
            assert selected_run.plan_snapshot == detail.run.plan_snapshot
            with postgres_connect(env.settings) as connection, connection.cursor() as cursor:
                store._write_attempt(cursor, attempt.model_copy(update={"plan_snapshot_identity": None}))
            return None

        monkeypatch.setattr(store, "_current_environment_reviews", change_attempt_in_independent_transaction)
        with pytest.raises(ValueError, match="身份在环境确认期间变化"):
            await store.start_item(item.id, attempt.lease_token, now)
        assert (await store.get_item(item.id)).status == "claimed"
        assert (await store.get_latest_attempt(item.id)).started_at is None


@pytest.mark.asyncio
async def test_execution_detail_returns_independent_nested_archive_content(tmp_path):
    async with planned(tmp_path, False) as (_, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="archive-copy", mode_key="api_testing"))
        item, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="original",
            limit=1, lease_seconds=60, now=now))[0]
        fixed = await store.get_execution_detail(detail.run.id, item.id, attempt.id)
        evidence = next(entry for entry in fixed.run.plan_snapshot.plan.evidence
            if isinstance(entry.payload.get("content"), dict))
        evidence.payload["content"]["returned_copy_mutation"] = True
        reread = await store.get_execution_detail(detail.run.id, item.id, attempt.id)
        assert reread.run.plan_snapshot == detail.run.plan_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_claimed_plan_change_starts_from_original_archive_without_checkpoint(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="claim-snapshot-change", mode_key="api_testing"))
        claimed, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="original",
            limit=1, lease_seconds=60, now=now))[0]
        changed = (await store.get_run(detail.run.id)).run.model_copy(deep=True)
        changed.plan_snapshot.plan.request.runtime_context["later_input"] = "not present when claimed"
        changed.plan_snapshot.plan.id = str(uuid4())
        replace_owned_run(env, store, changed, live)
        started = await store.start_item(claimed.id, attempt.lease_token, now)
        assert started.status == "running"
        fixed = await store.get_execution_detail(detail.run.id, claimed.id, attempt.id)
        assert fixed.run.plan_snapshot == detail.run.plan_snapshot
        after = await store.get_run(detail.run.id)
        assert next(item for item in after.items if item.id == claimed.id).status == "running"
        assert after.run.plan_snapshot == changed.plan_snapshot
        saved = await store.get_latest_attempt(claimed.id)
        assert saved.status == "running" and saved.checkpoint_version == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_claim_pins_complete_snapshot_and_recovery_inherits_original_identity(tmp_path, live):
    from src.application.test_runs.plan_mapping import json_digest
    from src.application.test_runs.run_store import PostgresTestRunStore

    async with planned(tmp_path, live) as (env, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="claim-snapshot-recovery", mode_key="api_testing"))
        claimed, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="original",
            limit=1, lease_seconds=60, now=now))[0]
        expected = {"plan_id": plan.id,
            "sha256": json_digest(detail.run.plan_snapshot.model_dump(mode="json"))}
        assert attempt.plan_snapshot_identity.model_dump(mode="json") == expected
        await store.start_item(claimed.id, attempt.lease_token, now)
        await store.save_checkpoint(claimed.id, attempt.lease_token, "owned-snapshot-test",
            {"sent": "retain the original checkpoint"}, 1, now)
        await store.recover_expired(detail.run.id, now + timedelta(seconds=61))
        changed = (await store.get_run(detail.run.id)).run.model_copy(deep=True)
        changed.plan_snapshot.plan.request.runtime_context["later_input"] = "different revision"
        replace_owned_run(env, store, changed, live)
        recovered = await store.claim_items(run_id=detail.run.id, worker_id="recovery",
            limit=5, lease_seconds=60, now=now + timedelta(seconds=62))
        item, successor = next(value for value in recovered if value[0].id == claimed.id)
        assert successor.recovered_from_attempt_id == attempt.id
        assert successor.plan_snapshot_identity == attempt.plan_snapshot_identity
        assert successor.checkpoint_payload == {"sent": "retain the original checkpoint"}
        fresh = PostgresTestRunStore(env.settings) if live else store
        assert (await fresh.get_latest_attempt(item.id)).plan_snapshot_identity == attempt.plan_snapshot_identity
        assert successor.plan_snapshot_identity.sha256 != json_digest(changed.plan_snapshot.model_dump(mode="json"))
        await fresh.start_item(item.id, successor.lease_token, now + timedelta(seconds=62))
        fixed = await fresh.get_execution_detail(detail.run.id, item.id, successor.id)
        assert fixed.run.plan_snapshot == detail.run.plan_snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("live", [False, LIVE])
async def test_original_attempt_without_snapshot_identity_is_not_retroactively_repinned(tmp_path, live):
    async with planned(tmp_path, live) as (env, store, _, service, plan, now, _):
        detail = await service.create(plan.project_id, plan.id,
            CasePlanRunRequest(creation_key="old-claim-snapshot", mode_key="api_testing"))
        claimed, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="old",
            limit=1, lease_seconds=60, now=now))[0]
        raw = attempt.model_dump(mode="json")
        raw.pop("plan_snapshot_identity", None)
        old = type(attempt).model_validate(raw)
        if live:
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                store._write_attempt(cur, old)
        else:
            store._attempts[old.id] = old
        await store.recover_expired(detail.run.id, now + timedelta(seconds=61))
        recovered = await store.claim_items(run_id=detail.run.id, worker_id="new",
            limit=5, lease_seconds=60, now=now + timedelta(seconds=62))
        item, successor = next(value for value in recovered if value[0].id == claimed.id)
        assert successor.plan_snapshot_identity is None
        assert "plan_snapshot_identity" not in successor.model_dump(mode="json")
        await store.start_item(item.id, successor.lease_token, now + timedelta(seconds=62))
