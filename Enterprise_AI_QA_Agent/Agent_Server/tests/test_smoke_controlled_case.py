"""Frozen Smoke Case -> native graph approval -> original Runner and settlement.

Official SDK/graph and PG/Redis/scoped RustFS are real; model replies, retrieval
ports and the loopback health target are controlled. No provider quality claim.
"""
from contextlib import asynccontextmanager, contextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from threading import Thread
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import messages_to_dict

from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.permissions.permission_service import PermissionService
from src.application.runtime.runtime_service import RuntimeService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.modes.smoke_testing_mode.contracts import (
    SmokeApiStep, SmokeAssertion, SmokeCase, SmokeExecutionPlan, SmokeStep,
)
from src.registry.agents import AgentRegistry
from src.registry.tools import ToolRegistry
from src.runtime.control import RuntimeControlRegistry
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.framework_approval_projection import FrameworkApprovalProjection
from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.case_planning import CasePlanningPolicy, CasePlanningRequest, CasePlanRunRequest
from src.schemas.project import ProjectCreateRequest
from src.schemas.session import ApprovalDecisionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import formal_source
from tests.test_case_planning import active_case, SequenceModel, finish, item
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_runtime import assembly, prepare
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_result import result_caps
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply, _tool_reply
from tests.test_framework_turn_context import build_assembly
from tests.test_live_postgres_concurrency import _drop_tables
from tests.test_rustfs_scoped_runtime import scoped_storage


KEY = "smoke-suite-runner"
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
        "RUN_LIVE_PLAN_RUN_CREATION", "RUN_LIVE_POSTGRES_TESTS", "RUN_LIVE_RUSTFS_TESTS",
    )), reason="requires isolated formal domain stores and scoped RustFS"),
]


@contextmanager
def health_target(status, *, following_status=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            response_status = following_status if requests and following_status is not None else status
            requests.append({"path": self.path, "status": response_status})
            body = b'{"status":"ok"}' if response_status == 200 else b'{"status":"unavailable"}'
            self.send_response(response_status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=target.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{target.server_port}/health", requests
    finally:
        target.shutdown()
        target.server_close()
        thread.join(5)
        assert not thread.is_alive()


@asynccontextmanager
async def smoke_case(h, plan, *, with_preparations=False):
    env, store, _suites, creator, *_ = h.reviewed_domain
    project = await env.projects.create(ProjectCreateRequest(project_key="controlled-smoke", name="Controlled Smoke"))
    plan.project_scope = project.id
    content = {"objective": "Execute the fixed reviewed health plan",
        "smoke_plan": plan.model_dump(mode="json"), "expected_status": 200}
    bundle = await active_case(env, project, "controlled-smoke", content, mode="smoke_testing")
    await env.service.save_policy(project.id, CasePlanningPolicy(action_binding_protocol="case-action-binding-v1"))
    def decision(context):
        target = item(context, "controlled-smoke", key="target")
        if not with_preparations:
            return finish(target)
        target["depends_on"] = ["seed"]
        def preparation(key, dependencies):
            return {"key": key, "kind": "prepare", "reason": "Use the owned fixed health plan",
                "evidence_ids": target["evidence_ids"], "depends_on": dependencies,
                "instructions": deepcopy(content)}
        return finish(preparation("seed", []), target, preparation("after-read", ["target"]))
    env.service._models = SequenceModel(decision)
    fixed = await env.service.create(project.id, CasePlanningRequest(
        objective=content["objective"], candidate_case_ids=[bundle.case.id]))
    assert fixed.status == "planned"
    session = await h.store.get_session(h.session_id)
    session.project_id, session.mode_key = project.id, "smoke_testing"
    await h.store.save_session(session)
    h.sessions._project_service = env.projects
    creator._sessions = h.store
    detail = await creator.create(project.id, fixed.id, CasePlanRunRequest(
        creation_key="controlled-smoke", mode_key="smoke_testing", session_id=h.session_id))
    selected, attempt = (await store.claim_items(run_id=detail.run.id, worker_id="smoke-source",
        limit=1, lease_seconds=300, now=datetime.now(timezone.utc)))[0]
    await store.start_item(selected.id, attempt.lease_token, datetime.now(timezone.utc))
    detail = await store.get_execution_detail(detail.run.id, selected.id, attempt.id)
    selected = next(row for row in detail.items if row.id == selected.id)
    context = build_agent_case_context(detail, selected, bundle.version)
    assert next(step for step in context.steps if step.item.key == "target").content_json == content
    assert selected.status == "running"
    assert [step.phase for step in context.steps] == (["before", "case", "after"] if with_preparations else ["case"])
    assert next(row for row in detail.attempts if row.id == attempt.id).plan_snapshot_identity is not None
    yield SimpleNamespace(project=project, version=bundle.version, fixed=fixed, detail=detail,
        item=selected, attempt=attempt, context=context, store=store, env=env)


async def prepare_smoke_input(s, tmp_path, models):
    p = assembly(s, tmp_path / "assembly", models)
    p.parts.agent_registry = AgentRegistry()
    p.request.agent_key = "smoke-testing-agent"
    p.request.skill_keys = []
    p.request.context = {"requested_tool_keys": [KEY]}
    p.runtime._turn_context_assembly = build_assembly(p.parts)
    asset = await prepare(s, p)
    state = asset.runtime_preparation.initial_state
    assert state["selected_agent_key"] == "smoke-testing-agent"
    assert state["model_visible_tool_keys"] == [KEY, "report-writer", "knowledge-rag"]
    assert s.session.mode_key == state["mode_key"] == "smoke_testing"
    return asset


@asynccontextmanager
async def smoke_ports(h, objects, projects):
    suffix = uuid4().hex[:12]
    h.settings.database.postgres_tool_job_table = "smoke_job_" + suffix
    h.settings.database.postgres_tool_artifact_table = "smoke_artifact_" + suffix
    jobs = PostgresToolJobStore(h.settings)
    await jobs.initialize()
    h.jobs = ToolJobService(jobs)
    h.policy._evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
    h.models.set_framework_model_call_policy(h.policy)
    h.tool_registry = ToolRegistry()
    h.tools = ToolRuntimeService(settings=h.settings, tool_job_service=h.jobs,
        artifact_storage_service=objects, project_service=projects)
    catalog = h.tools._smoke_testing_mode_runtime._plan_store._catalog_store
    catalog_tables = []
    for field in ("plan", "version", "run", "regression", "binding"):
        table = "smoke_" + field + "_" + suffix
        setattr(catalog, field + "_table", table)
        catalog_tables.insert(0, table)
    h.projector = FrameworkApprovalProjection(h.settings, sessions=h.store, jobs=h.jobs)
    h.runtime = RuntimeService(graph=None, model_runtime_service=h.models, tool_runtime_service=h.tools,
        tool_registry=h.tool_registry, runtime_control=RuntimeControlRegistry(), permission_service=PermissionService(),
        tool_job_service=h.jobs, framework_approval_projection=h.projector,
        framework_approval_continuation=FrameworkApprovalContinuation(h.settings, sessions=h.store, jobs=h.jobs),
        deep_agent_enabled=True, deep_agent_governed_tools_enabled=True)
    try:
        await h.tools._smoke_testing_mode_runtime._plan_store.initialize()
        yield h
    finally:
        _drop_tables(h.settings, [*catalog_tables, h.settings.database.postgres_tool_artifact_table,
            h.settings.database.postgres_tool_job_table])


def graph_replies(transport, arguments, decision, *, rejected=False):
    tool = _tool_reply(transport)
    if transport == "openai_chat_completions":
        tool["choices"][0]["message"]["tool_calls"][0]["function"] = {
            "name": KEY, "arguments": json.dumps(arguments)}
    elif transport == "openai_responses":
        tool["id"] = "resp_smoke_tool"
        tool["output"][0].update(name=KEY, arguments=json.dumps(arguments))
    elif transport == "anthropic_messages":
        tool["content"] = [{"type": "tool_use", "id": "native-call", "name": KEY, "input": arguments}]
    else:
        tool["candidates"][0]["content"]["parts"][0]["functionCall"].update(name=KEY, args=arguments)
    calls, references = [], []

    def respond(body):
        calls.append(deepcopy(body))
        if len(calls) == 1:
            return deepcopy(tool)
        # Read only actual protocol tool-result blocks. A user document cannot
        # inject a receipt call_id through an unrelated output_reference key.
        if transport == "openai_chat_completions":
            outputs = [entry["content"] for entry in body["messages"] if entry.get("role") == "tool"]
        elif transport == "openai_responses":
            outputs = [entry["output"] for entry in body["input"] if entry.get("type") == "function_call_output"]
        elif transport == "anthropic_messages":
            outputs = [block["content"] for entry in body["messages"] if entry.get("role") == "user"
                for block in entry["content"] if isinstance(block, dict) and block.get("type") == "tool_result"]
        else:
            outputs = [part["functionResponse"]["response"] for entry in body["contents"]
                for part in entry.get("parts", []) if "functionResponse" in part]
        output, = outputs
        if isinstance(output, list):
            output = "".join(block["text"] for block in output if block.get("type") == "text")
        if decision == "approved":
            output = json.loads(output) if isinstance(output, str) else output
            references.append(output["output_reference"])
        else:
            # Official HITL produces native rejection feedback without a
            # business output reference because the Runner did not execute.
            assert "Human denied execution." in (output if isinstance(output, str) else json.dumps(output))
        receipt = {"schema_version": 1, "steps": [{"item_key": "target",
            # Even a model's incorrect pass claim on HTTP500 must be judged by
            # the existing evidence evaluator, never by this synthetic answer.
            "status": "passed" if decision == "approved" and not rejected else "blocked",
            "summary": "Reviewed HTTP health evidence", "checks": [{
                "name": "health HTTP status", "expected_path_tokens": ["expected_status"], "operator": "equals",
                "observations": [{"call_id": output["output_reference"]["call_id"],
                    "output_path_tokens": ["run_result", "case_results", "0", "evidence", "0", "status_code"]}],
            }] if decision == "approved" and not rejected else [], "outputs": {}}]}
        final = _reply(transport)
        text = json.dumps(receipt)
        if transport == "openai_chat_completions":
            final["choices"][0]["message"]["content"] = text
        elif transport == "openai_responses":
            final["output"][0]["content"][0]["text"] = text
        elif transport == "anthropic_messages":
            final["content"][0]["text"] = text
        else:
            final["candidates"][0]["content"]["parts"][0]["text"] = text
        return final
    return respond, calls, references


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("decision,http_status", [("approved", 200), ("approved", 500), ("denied", 200)])
async def test_fixed_smoke_case_uses_native_approval_runner_and_settlement(
        formal_harness, tmp_path, transport, decision, http_status, *, catalog_drift=False):
    h0 = formal_harness
    with health_target(http_status) as (target, requests):
        assertion = SmokeAssertion(kind="status_code", target=target, expected=200)
        plan = SmokeExecutionPlan(title="Reviewed health", target_url=target, cases=[SmokeCase(
            title="GET health", case_type="api", assertions=[assertion], steps=[SmokeStep(
                title="GET health", step_type="api", assertions=[assertion],
                api=SmokeApiStep(method="GET", url=target, expected_status=200))])])
        async with scoped_storage(tmp_path, object_patterns=("smoke-plans/*", "framework-models/*")) as (objects, _admin, bucket):
            h0.settings.storage = objects._settings.storage.model_copy(deep=True)
            async with smoke_case(h0, plan) as formal:
                arguments = {"action": "execute_approved_plan", "plan_id": plan.plan_id, "plan_version": plan.version,
                    "_case_action": {"item_key": "target"}}
                respond, calls, references = graph_replies(transport, arguments, decision, rejected=catalog_drift)
                with _provider(transport, response_factory=respond) as (url, sends):
                    configuration = _config(transport, url)
                    async with formal_source(h0, formal, configuration) as s:
                        prepared = []
                        async def prepare_input(models):
                            prepared.append(await prepare_smoke_input(s, tmp_path, models))
                            return prepared[-1]
                        execution_caps = result_caps()
                        async with execution(s, configuration, prepare_input=prepare_input,
                                claim_capabilities=execution_caps) as h, smoke_ports(h, objects, formal.env.projects):
                            catalog_plan = plan.model_copy(deep=True)
                            if catalog_drift:
                                catalog_plan.target_url = target.replace("/health", "/replacement")
                                catalog_plan.cases[0].steps[0].api.url = catalog_plan.target_url
                            saved_plan, warnings = await h.tools._smoke_testing_mode_runtime._plan_store.save_plan_version(catalog_plan)
                            assert warnings == [] and saved_plan.plan_id == plan.plan_id
                            caps = replace(execution_caps, controlled_case_approval_finalization_available=True,
                                controlled_case_approval_assessment_available=True, controlled_case_approval_settlement_available=True)
                            waits = ControlledCaseApprovalWaits(s.h.tasks, projection=h.projector)
                            submissions = ControlledCaseApprovalSubmission(waits)
                            continuations = ControlledCaseApprovalContinuations(submissions)
                            settlements = ControlledCaseSettlements(s.h.tasks)
                            runtime = ControlledCaseRuntime(runtime_service=h.runtime, session_service=s.h.sessions,
                                assessment_service=ControlledCaseAssessments(s.h.tasks), settlement_service=settlements,
                                approval_wait_service=waits)
                            worker = ControlledCaseExecutor(task_store=s.h.tasks, graph_adapter=h.adapter,
                                approval_continuations=continuations, framework_capabilities=caps)
                            pending = await runtime.execute(h.task, executor=worker, resource_id="smoke-initial",
                                fencing_token=1, capabilities=caps)
                            assert pending.approval_wait_receipt is not None and len(calls) == 1 and requests == []
                            assert (await formal.store.get_item(s.item.id)).status == "waiting_approval"
                            job, = await h.jobs.list_jobs(session_id=s.session.id)
                            assert job.input_payload == arguments and job.status.value == "waiting_approval"
                            p = SimpleNamespace(s=s, h=h)
                            task = await submissions.submit(wire(p, h.task.id), pending.approval_wait_receipt.batch[0].approval_id,
                                ApprovalDecisionRequest(decision=decision), capabilities=caps)
                            delivery = wire(p, task.id)
                            task = await continuations.claim(delivery, worker_id="smoke-approval", capabilities=caps)
                            assert task.runtime_owner.controlled_case_lease.run_item_execution_attempt_id == s.attempt.id
                            assert task.runtime_owner.owner_epoch > h.task.runtime_owner.owner_epoch
                            result = await runtime.execute(task, executor=worker, resource_id="smoke-approval",
                                fencing_token=2, capabilities=caps)
                            assert result.result_asset and result.conversation_response and result.assessment_asset and result.settlement_receipt
                            saved = await formal.store.get_run(s.item.run_id)
                            selected = next(row for row in saved.items if row.id == s.item.id)
                            # Original Assessment treats failed ToolJobs as
                            # settled but unusable evidence (check=not_run).
                            expected = "passed" if decision == "approved" and http_status == 200 and not catalog_drift else "blocked"
                            (tmp_path / "smoke-assessment.json").write_text(json.dumps({
                                "expected": expected, "actual": selected.status, "actual_http": requests,
                                "assessment": result.assessment_asset.model_dump(mode="json")}, indent=2), encoding="utf-8")
                            target_count = int(decision == "approved" and not catalog_drift)
                            assert requests == ([{"path": "/health", "status": http_status}] if target_count else [])
                            assert selected.status == expected and selected.result_id == result.settlement_receipt.result_id
                            assert len(saved.results) == 1 and saved.results[0].attempt_id == s.attempt.id
                            job = await h.jobs.get_job(job.id)
                            assert job.status.value == (("completed" if http_status == 200 and not catalog_drift else "failed")
                                if decision == "approved" else "denied")
                            assert references == ([{"call_id": job.call_id, "output_path_tokens": []}]
                                if decision == "approved" else [])
                            if catalog_drift:
                                assert job.output_payload["error"] == "fixed_smoke_plan_mismatch"
                                verification, = result.assessment_asset.verification_results
                                assert verification.metadata["checks"] == []
                            elif decision == "approved":
                                verification, = result.assessment_asset.verification_results
                                check, = verification.metadata["checks"]
                                assert check["actual"] == http_status and check["expected"] == 200
                                assert check["method"] == "deterministic"
                                assert check["status"] == ("passed" if http_status == 200 else "not_run")
                            assert len(calls) == len(sends) == 2
                            ledger = await s.calls.snapshot(s.binding)
                            assert ledger.reserved_calls == 2 and ledger.actual_tokens == 20
                            assert all(call.phase == "completed" for call in ledger.calls)
                            uploads = await s.calls.evidence_uploads(s.binding)
                            assert len(uploads) == 8
                            for upload in uploads:
                                raw = (await objects.read_object_uri(upload.target.storage_uri))["content"]
                                assert len(raw) == upload.target.size_bytes
                                assert hashlib.sha256(raw).hexdigest() == upload.target.sha256
                            native = result.graph_outcome.native_terminal.values["messages"]
                            assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
                            assert messages_to_dict(native[:1]) == prepared[0].graph_input.framework_messages
                            assert messages_to_dict(deserialize_messages(result.state["framework_messages"])) == messages_to_dict(native)
                            assert native[2].tool_call_id == native[1].tool_calls[0]["id"]
                            assets = {}
                            if decision == "approved" and not catalog_drift:
                                output = job.output_payload
                                assert output["storage_warnings"] == []
                                assert output["plan_id"] == plan.plan_id and output["plan_version"] == plan.version
                                assert output["run_result"]["case_results"][0]["evidence"][0]["status_code"] == http_status
                                for key, uri in output["run_result"]["rustfs_uris"].items():
                                    raw = (await objects.read_object_uri(uri))["content"]
                                    assets[key] = {"uri": uri, "sha256": hashlib.sha256(raw).hexdigest()}
                                assert len(assets) == 4
                            before = await s.calls.snapshot(s.binding), job, saved
                            reader = ControlledCaseResultReader(s.h.tasks, approval_continuations=continuations, capabilities=caps)
                            for _ in range(2):
                                assert await settlements.acknowledge_delivery(delivery, capabilities=caps,
                                    controlled_case_reader=reader) == result.settlement_receipt
                            assert before == (await s.calls.snapshot(s.binding), await h.jobs.get_job(job.id),
                                await formal.store.get_run(s.item.run_id))
                            assert len(sends) == 2 and len(requests) == target_count
                            (tmp_path / "smoke-controlled-outcome.json").write_text(json.dumps({
                                "transport": transport, "decision": decision, "catalog_drift": catalog_drift,
                                "http": requests, "case_version_id": s.version.id,
                                "run_item_id": s.item.id, "status": selected.status, "model_requests": len(sends),
                                "native_messages": messages_to_dict(native), "assets": assets, "owned_bucket": bucket,
                                "settlement": result.settlement_receipt.model_dump(mode="json"),
                            }, indent=2), encoding="utf-8")


@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_fixed_smoke_catalog_drift_cannot_execute_after_native_approval(formal_harness, tmp_path, transport):
    await test_fixed_smoke_case_uses_native_approval_runner_and_settlement(
        formal_harness, tmp_path, transport, "approved", 200, catalog_drift=True)
