"""Formal native approval owns matrix dispatch; queued work is not a result."""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import hashlib
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
from langchain_core.messages import messages_to_dict

from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.permissions.permission_service import PermissionService
from src.application.orchestration.input_orchestrator_service import InputOrchestratorService
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.runtime.runtime_service import RuntimeService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService, ToolExecutionContext
from src.application.runtime.case_action_binding import CaseActionBinding
from src.registry.agents import AgentRegistry
from src.registry.tools import ToolRegistry
from src.registry.modes import ModeRegistry
from src.runtime.control import RuntimeControlRegistry
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
from src.runtime.framework_approval_projection import FrameworkApprovalProjection
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.session import ApprovalDecisionRequest, SendMessageRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_controlled_case import formal_source
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_compatibility_frozen_plan import compatibility_case, matrix_plan
from tests.test_compatibility_runner_service import _Settings
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_result import result_caps
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_runtime import assembly, prepare
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply, _tool_reply
from tests.test_framework_turn_context import build_assembly
from tests.test_live_postgres_concurrency import _drop_tables
from tests.test_rustfs_scoped_runtime import scoped_storage


KEY = "compatibility-test-runner"
pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
        "RUN_LIVE_PLAN_RUN_CREATION", "RUN_LIVE_POSTGRES_TESTS", "RUN_LIVE_RUSTFS_TESTS",
    )), reason="requires original formal stores, official graph/SDK and scoped RustFS"),
]


async def prepare_compatibility_input(s, tmp_path, models):
    # This fixture owns only loopback targets. Use the same server Session
    # orchestration as ControlledCaseSubmission; never derive authority from a plan.
    server_session = await s.h.store.get_session(s.session.id)
    server_session.metadata["resource_scope"] = {"project_url": "http://127.0.0.1:1"}
    server_session.metadata["environment"] = "testing"
    await s.h.store.save_session(server_session)
    p = assembly(s, tmp_path / "assembly", models)
    p.parts.agent_registry = AgentRegistry()
    p.request.agent_key = "compatibility-testing-agent"
    p.request.skill_keys = []
    p.request.context = InputOrchestratorService(ModeRegistry()).orchestrate(server_session,
        SendMessageRequest(content=p.request.user_message, context={"requested_tool_keys": [KEY]})).context
    assert p.request.context["trusted_resource_scope"] == server_session.metadata["resource_scope"]
    p.runtime._turn_context_assembly = build_assembly(p.parts)
    asset = await prepare(s, p)
    state = asset.runtime_preparation.initial_state
    assert state["selected_agent_key"] == "compatibility-testing-agent"
    assert KEY in state["model_visible_tool_keys"] and KEY in state["approval_required_tool_keys"]
    assert state["mode_key"] == s.session.mode_key == "compatibility_testing"
    assert asset.schema_version == 5
    assert asset.verification_preparation.schema_version == asset.verification_preparation.rules_version == 2
    return asset


@asynccontextmanager
async def compatibility_ports(h, objects, projects, queue):
    suffix = uuid4().hex[:12]
    h.settings.database.postgres_tool_job_table = "compat_job_" + suffix
    h.settings.database.postgres_tool_artifact_table = "compat_artifact_" + suffix
    jobs = PostgresToolJobStore(h.settings)
    await jobs.initialize()
    h.jobs = ToolJobService(jobs)
    h.policy._evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
    h.models.set_framework_model_call_policy(h.policy)
    h.tool_registry = ToolRegistry()
    h.tools = ToolRuntimeService(settings=h.settings, tool_job_service=h.jobs,
        artifact_storage_service=objects, project_service=projects, compatibility_runner_service=queue)
    h.projector = FrameworkApprovalProjection(h.settings, sessions=h.store, jobs=h.jobs)
    h.runtime = RuntimeService(graph=None, model_runtime_service=h.models, tool_runtime_service=h.tools,
        tool_registry=h.tool_registry, runtime_control=RuntimeControlRegistry(), permission_service=PermissionService(),
        tool_job_service=h.jobs, framework_approval_projection=h.projector,
        framework_approval_continuation=FrameworkApprovalContinuation(h.settings, sessions=h.store, jobs=h.jobs),
        deep_agent_enabled=True, deep_agent_governed_tools_enabled=True)
    try:
        yield h
    finally:
        _drop_tables(h.settings, [h.settings.database.postgres_tool_artifact_table,
            h.settings.database.postgres_tool_job_table])


def compatibility_tool_reply(transport, arguments, *, call_id="native-call"):
    first = _tool_reply(transport)
    if transport == "openai_chat_completions":
        first["choices"][0]["message"]["tool_calls"][0]["id"] = call_id
        first["choices"][0]["message"]["tool_calls"][0]["function"] = {
            "name": KEY, "arguments": json.dumps(arguments)}
    elif transport == "openai_responses":
        first["id"] = "resp_compatibility_" + call_id
        first["output"][0].update(id="fc_" + call_id, call_id=call_id, name=KEY, arguments=json.dumps(arguments))
    elif transport == "anthropic_messages":
        first["content"] = [{"type": "tool_use", "id": call_id, "name": KEY, "input": arguments}]
    else:
        first["candidates"][0]["content"]["parts"][0]["functionCall"].update(id=call_id, name=KEY, args=arguments)
    return first


def compatibility_tool_outputs(transport, body):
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
    return ["".join(block["text"] for block in output if block.get("type") == "text")
        if isinstance(output, list) else output for output in outputs]


def compatibility_text_reply(transport, text):
    final = _reply(transport)
    if transport == "openai_chat_completions":
        final["choices"][0]["message"]["content"] = text
    elif transport == "openai_responses":
        final["output"][0]["content"][0]["text"] = text
    elif transport == "anthropic_messages":
        final["content"][0]["text"] = text
    else:
        final["candidates"][0]["content"]["parts"][0]["text"] = text
    return final


def dispatch_replies(transport, arguments, scenario):
    first = compatibility_tool_reply(transport, arguments)
    calls = []

    def respond(body):
        calls.append(deepcopy(body))
        if len(calls) == 1:
            return deepcopy(first)
        output, = compatibility_tool_outputs(transport, body)
        if scenario == "denied":
            assert "Human denied execution." in (output if isinstance(output, str) else json.dumps(output))
        else:
            output = json.loads(output) if isinstance(output, str) else output
            # This is the real governed tool response, not a test-private Job.
            assert output["output_reference"]["call_id"]
        checks = []
        if scenario == "echo":
            checks = [{"name": "Echoed plan input is equal; Runner has not executed",
                "operator": "equals", "expected_path_tokens": ["compatibility_plan", "product", "entrypoint"],
                "observations": [{"call_id": output["output_reference"]["call_id"],
                    "output_path_tokens": ["plan", "product", "entrypoint"]}]}]
        # Neither zero assertions nor an echoed input proves target execution.
        text = json.dumps({"schema_version": 1, "steps": [{"item_key": "target", "status": "passed",
            "summary": "Model claims the matrix passed without final Runner assertions.", "checks": checks, "outputs": {}}]})
        return compatibility_text_reply(transport, text)
    return respond, calls


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("scenario", ["queued", "drift", "denied", "echo"])
async def test_native_approval_preserves_fixed_dispatch_and_requires_real_assertions(
        formal_harness, tmp_path, transport, scenario):
    h0, plan = formal_harness, matrix_plan()
    queue = CompatibilityRunnerService(settings=_Settings(tmp_path / "runner"))
    async with scoped_storage(tmp_path, object_patterns=("framework-models/*",)) as (objects, _admin, _bucket):
        h0.settings.storage = objects._settings.storage.model_copy(deep=True)
        async with compatibility_case(h0, plan) as formal:
            changed = plan.model_copy(deep=True)
            if scenario == "drift":
                changed.product.entrypoint = "http://127.0.0.1:1/replacement"
            arguments = {"action": "execute_approved_plan", "plan": changed.model_dump(mode="json"),
                "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"],
                "case_action_origin": {"tool_job_id": "model-injected-job", "call_id": "model-injected-call"},
                "_case_action": {"item_key": "target"}}
            respond, calls = dispatch_replies(transport, arguments, scenario)
            with _provider(transport, response_factory=respond) as (url, sends):
                configuration = _config(transport, url)
                async with formal_source(h0, formal, configuration) as s:
                    prepared = []
                    async def prepare_input(models):
                        prepared.append(await prepare_compatibility_input(s, tmp_path, models))
                        return prepared[-1]
                    caps = replace(result_caps(), controlled_case_approval_finalization_available=True,
                        controlled_case_approval_assessment_available=True, controlled_case_approval_settlement_available=True)
                    async with execution(s, configuration, prepare_input=prepare_input, claim_capabilities=caps) as h, \
                            compatibility_ports(h, objects, formal.env.projects, queue):
                        waits = ControlledCaseApprovalWaits(s.h.tasks, projection=h.projector)
                        submissions = ControlledCaseApprovalSubmission(waits)
                        continuations = ControlledCaseApprovalContinuations(submissions)
                        settlements = ControlledCaseSettlements(s.h.tasks)
                        runtime = ControlledCaseRuntime(runtime_service=h.runtime, session_service=s.h.sessions,
                            assessment_service=ControlledCaseAssessments(s.h.tasks), settlement_service=settlements,
                            approval_wait_service=waits)
                        worker = ControlledCaseExecutor(task_store=s.h.tasks, graph_adapter=h.adapter,
                            approval_continuations=continuations, framework_capabilities=caps)
                        pending = await runtime.execute(h.task, executor=worker, resource_id="compatibility-initial",
                            fencing_token=1, capabilities=caps)
                        assert pending.approval_wait_receipt is not None
                        assert len(calls) == 1 and await queue.list_tasks() == [] and not queue._state_path.exists()
                        assert (await formal.store.get_item(s.item.id)).status == "waiting_approval"
                        job, = await h.jobs.list_jobs(session_id=s.session.id)
                        assert job.input_payload == arguments and job.status.value == "waiting_approval"
                        p = SimpleNamespace(s=s, h=h)
                        task = await submissions.submit(wire(p, h.task.id), pending.approval_wait_receipt.batch[0].approval_id,
                            ApprovalDecisionRequest(decision="denied" if scenario == "denied" else "approved"),
                            capabilities=caps)
                        delivery = wire(p, task.id)
                        task = await continuations.claim(delivery, worker_id="compatibility-approval", capabilities=caps)
                        result = await runtime.execute(task, executor=worker, resource_id="compatibility-approval",
                            fencing_token=2, capabilities=caps)
                        assert result.result_asset and result.conversation_response and result.assessment_asset and result.settlement_receipt
                        saved = await formal.store.get_run(s.item.run_id)
                        selected = next(row for row in saved.items if row.id == s.item.id)
                        if scenario == "echo":
                            (tmp_path / "compatibility-echo-observed.json").write_text(json.dumps({
                                "run": saved.model_dump(mode="json"),
                                "job": (await h.jobs.get_job(job.id)).model_dump(mode="json"),
                                "tasks": [t.model_dump(mode="json") for t in await queue.list_tasks()],
                            }, indent=2), encoding="utf-8")
                        assert selected.status == "blocked" and selected.result_id == result.settlement_receipt.result_id
                        assert len(saved.results) == 1 and saved.results[0].attempt_id == s.attempt.id
                        verification, = result.assessment_asset.verification_results
                        # The existing aggregator reports partial when a
                        # required, counted server criterion is not_run.
                        assert verification.status.value == "partial"
                        assert verification.metadata["reported_status"] == "passed"
                        assert verification.assertion_count == (2 if scenario == "echo" else 1)
                        server_check, = [row for row in verification.metadata["checks"] if row["method"] == "server_compatibility"]
                        assert server_check["status"] == "not_run" and server_check["reason"] == "runner_matrix_not_assessed"
                        assert server_check["actual"] is None and server_check["expected"] == plan.model_dump(mode="json")
                        assert verification.passed_count == int(scenario == "echo") and verification.failed_count == 0
                        if scenario == "echo":
                            assert verification.metadata["checks"][0]["status"] == "passed"
                        job = await h.jobs.get_job(job.id)
                        assert job.status.value == {"queued": "partial", "echo": "partial", "drift": "failed", "denied": "denied"}[scenario]
                        if scenario == "drift":
                            assert job.output_payload["error"] == "fixed_compatibility_plan_mismatch"
                        tasks = await queue.list_tasks()
                        assert len(tasks) == int(scenario in {"queued", "echo"})
                        if tasks:
                            queued, = tasks
                            assert queued.status == "queued" and queued.result == {}
                            assert queued.case_ids == ["launch"] and queued.environment_id == "chrome"
                            assert queued.metadata["product"] == plan.product.model_dump(mode="json")
                            assert queued.metadata["case_action_origin"] == {
                                "tool_job_id": job.id, "tool_key": KEY, "call_id": job.call_id,
                                "case_action_binding": job.metadata["case_action_binding"],
                            }
                            for projected in (job.output_payload["dispatch_plan"]["tasks"][0],
                                    job.output_payload["runner_queue"]["tasks"][0]):
                                assert projected["metadata"]["case_action_origin"] == queued.metadata["case_action_origin"]
                            reloaded = CompatibilityRunnerService(settings=_Settings(tmp_path / "runner"))
                            assert (await reloaded.read_task_snapshot(queued.task_id)).metadata["case_action_origin"] == (
                                queued.metadata["case_action_origin"])
                            binding = queued.metadata["case_action_origin"]["case_action_binding"]
                            assert (binding["project_id"], binding["run_id"], binding["run_item_id"],
                                binding["attempt_id"], binding["session_id"], binding["turn_id"],
                                binding["item_key"], binding["phase"]) == (
                                formal.context.project_id, s.item.run_id, s.item.id, s.attempt.id,
                                s.session.id, s.binding.turn_id, "target", "case")
                            prior = queue._state_path.read_bytes(), await h.jobs.get_job(job.id)
                            observed = await h.tools._compatibility_testing_mode_runtime.handle({
                                "action": "get_dispatch_result", "origin_tool_job_id": job.id,
                                "dispatch_id": queued.dispatch_id,
                            }, ToolExecutionContext(session_id=s.session.id, turn_id=s.binding.turn_id,
                                trace_id="native-read", user_message="Read original dispatch", normalized_input="read",
                                context_bundle={**formal.context.runtime_context(), "case_execution_managed": True,
                                    "attempt_id": s.attempt.id},
                                case_action_binding=CaseActionBinding.model_validate(binding)))
                            assert observed["ok"] is True and observed["runner_terminal"] is False
                            assert observed["adjudication_status"] == "not_assessed"
                            assert observed["runner_results"][0]["task_id"] == queued.task_id
                            assert (queue._state_path.read_bytes(), await h.jobs.get_job(job.id)) == prior
                        else:
                            assert not queue._state_path.exists()
                        ledger = await s.calls.snapshot(s.binding)
                        assert len(calls) == len(sends) == ledger.reserved_calls == 2 and ledger.actual_tokens == 20
                        assert all(call.phase == "completed" for call in ledger.calls)
                        uploads = await s.calls.evidence_uploads(s.binding)
                        assert len(uploads) == 8
                        for upload in uploads:
                            raw = (await objects.read_object_uri(upload.target.storage_uri))["content"]
                            assert len(raw) == upload.target.size_bytes and hashlib.sha256(raw).hexdigest() == upload.target.sha256
                        native = result.graph_outcome.native_terminal.values["messages"]
                        assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
                        assert messages_to_dict(native[:1]) == prepared[0].graph_input.framework_messages
                        assert messages_to_dict(deserialize_messages(result.state["framework_messages"])) == messages_to_dict(native)
                        assert native[2].tool_call_id == native[1].tool_calls[0]["id"]
                        before = await s.calls.snapshot(s.binding), job, saved, [t.model_dump(mode="json") for t in tasks]
                        state_bytes = queue._state_path.read_bytes() if tasks else None
                        reader = ControlledCaseResultReader(s.h.tasks, approval_continuations=continuations, capabilities=caps)
                        for _ in range(2):
                            assert await settlements.acknowledge_delivery(delivery, capabilities=caps,
                                controlled_case_reader=reader) == result.settlement_receipt
                        assert before == (await s.calls.snapshot(s.binding), await h.jobs.get_job(job.id),
                            await formal.store.get_run(s.item.run_id), [t.model_dump(mode="json") for t in await queue.list_tasks()])
                        if tasks:
                            assert queue._state_path.read_bytes() == state_bytes
                        assert len(sends) == 2
                        (tmp_path / "compatibility-controlled-outcome.json").write_text(json.dumps({
                            "transport": transport, "scenario": scenario, "case_version_id": s.version.id,
                            "run_item_id": s.item.id, "status": selected.status, "model_requests": len(sends),
                            "native_messages": messages_to_dict(native), "queued_task_count": len(tasks),
                            "job": job.model_dump(mode="json"), "settlement": result.settlement_receipt.model_dump(mode="json"),
                        }, indent=2), encoding="utf-8")
