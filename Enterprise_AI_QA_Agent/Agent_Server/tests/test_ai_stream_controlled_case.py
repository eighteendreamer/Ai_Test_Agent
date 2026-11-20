"""Reviewed SDK load through original formal owners and approval settlement.

The planner/provider replies are controlled; official graph/SDK and the four
stores are real. A finite sample count is not an AI performance SLA.
"""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest
from langchain_core.messages import HumanMessage, messages_to_dict

from src.application.deep_agents.framework_transcript import serialize_messages, deserialize_messages
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphRequest
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.runtime.tool_runtime_service import ToolRuntimeService, ToolExecutionContext
from src.application.performance.ai_stream_load import AIStreamLoadReference
from src.application.test_runs.controlled_case_preparation import prepare_controlled_case_input
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.schemas.agent_task import AgentTaskCommandV2
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.model_config import ModelInvocationParameters
from src.schemas.model_config import ModelInvocationRequest
from src.schemas.session import CreateSessionRequest, ApprovalDecisionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness, reviewed_case, workload
from tests.test_ai_stream_load import evidence_scope
from tests.test_ai_stream_load_tool import KEY, tool_scope, load_artifact
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_runtime import assembly, prepare
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_result import result_caps
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply, _tool_reply
from tests.test_framework_turn_context import build_assembly
from tests.test_live_postgres_concurrency import _drop_tables
from tests.test_runtime_binding_persistence import make_binding


def context():
    return ToolExecutionContext(session_id="port-session", turn_id="port-turn", trace_id="port-test",
        user_message="fixture", normalized_input="fixture", context_bundle={})


@pytest.mark.asyncio
async def test_ai_reference_requires_explicit_domain_port_and_never_falls_into_http():
    tools = ToolRuntimeService()
    assert tools._ai_stream_load_runner is None
    class HTTP:
        async def handle(self, *args):
            pytest.fail("An AI reference entered the HTTP performance mode")
    tools._performance_testing_mode_runtime = HTTP()
    with pytest.raises(RuntimeError, match="AI stream load runner.*configured"):
        await tools._handlers[KEY]({"ai_stream_load_ref": {}}, context())


@pytest.mark.asyncio
async def test_explicit_ai_port_keeps_original_handler_and_http_route():
    calls = []
    class AI:
        async def handle_ai_stream_load(self, arguments, ctx):
            calls.append(("ai", arguments, ctx))
            return {"source": "ai"}
    class HTTP:
        async def handle(self, arguments, ctx):
            calls.append(("http", arguments, ctx))
            return {"source": "http"}
    tools = ToolRuntimeService(ai_stream_load_runner=AI())
    tools._performance_testing_mode_runtime = HTTP()
    ctx = context()
    assert tools._handlers[KEY].__name__ == "_run_performance_test_runner"
    for arguments in ({"ai_stream_load_ref": {}}, {"ai_stream_load_plan": {}}):
        assert await tools._handlers[KEY](arguments, ctx) == {"source": "ai"}
    assert await tools._handlers[KEY]({"action": "run"}, ctx) == {"source": "http"}
    assert [entry[0] for entry in calls] == ["ai", "ai", "http"]
    assert all(entry[2] is ctx for entry in calls)


@asynccontextmanager
async def formal_source(h, formal, configuration, *, release_capabilities=None):
    calls = PostgresFrameworkModelCalls(h.settings)
    await calls.initialize()
    try:
        session = await h.sessions.create_internal_session(CreateSessionRequest(
            title="Reviewed formal case", project_id=formal.project.id, mode_key=formal.detail.run.mode_key,
            metadata={"source": "test_run_agent_execution", "run_id": formal.detail.run.id,
                "run_item_id": formal.item.id}))
        turn = str(uuid5(NAMESPACE_URL, f"case-run:{formal.detail.run.id}:{formal.item.id}:{formal.attempt.id}"))
        snapshot = ModelInvocationParameters.from_configuration(configuration)
        release_fields = ({"release_reference": release_capabilities.release_reference,
            "dependency_lock_sha256": release_capabilities.dependency_lock_sha256} if release_capabilities is not None else {})
        binding = make_binding(session.id, turn, runtime_kind="langgraph", model_config_fingerprint=snapshot.fingerprint, **release_fields)
        graph_request = ControlledCaseGraphRequest(session_id=session.id, turn_id=turn, trace_id="reviewed-ai-case",
            model_key=configuration.key, checkpoint_namespace=binding.checkpoint_namespace,
            system_prompt="Replaced by original formal assembly before admission.", framework_messages=serialize_messages([
                HumanMessage(id="reviewed-ai-input", content=formal.fixed.request.objective)]))
        asset = prepare_controlled_case_input(detail=formal.detail, item=formal.item, version=formal.version,
            attempt_id=formal.attempt.id, binding=binding, graph_request=graph_request)
        command = AgentTaskCommandV2(operation="case_execute", task_id=str(uuid4()), session_id=session.id,
            turn_id=turn, request_id="reviewed-ai-case", trace_id=graph_request.trace_id, project_id=formal.project.id,
            run_id=formal.detail.run.id, run_item_id=formal.item.id, reference_id=formal.version.id,
            runtime_binding=binding, case_execution_input=asset)
        budget = FrameworkModelBudget(schema_version=2, max_calls=8, max_tokens=500_000,
            deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            model_configurations={configuration.key: snapshot}, model_config_fingerprints={configuration.key: snapshot.fingerprint})
        yield SimpleNamespace(h=h, d=SimpleNamespace(runs=formal.store, cases=formal.env.cases._store),
            env=formal.env, session=session, detail=formal.detail, item=formal.item, attempt=formal.attempt,
            version=formal.version, binding=binding, graph_request=graph_request, asset=asset, command=command,
            budget=budget, calls=calls)
    finally:
        _drop_tables(h.settings, [calls.uploads_table, calls.calls_table, calls.budgets_table])


def provider_replies(transport, arguments, receipt):
    tool = _tool_reply(transport)
    if transport == "openai_chat_completions":
        tool["choices"][0]["message"]["tool_calls"][0]["function"] = {"name": KEY, "arguments": json.dumps(arguments)}
    elif transport == "openai_responses":
        tool["id"] = "resp_reviewed_ai_tool"
        tool["output"][0].update(name=KEY, arguments=json.dumps(arguments))
    elif transport == "anthropic_messages":
        tool["content"] = [{"type": "tool_use", "id": "native-call", "name": KEY, "input": arguments}]
    else:
        tool["candidates"][0]["content"]["parts"][0]["functionCall"].update(name=KEY, args=arguments)
    graph_calls, loads = [], []
    def text_blocks(value):
        if isinstance(value, str):
            return [value]
        if isinstance(value, list):
            return [text for block in value for text in text_blocks(block)]
        if isinstance(value, dict) and isinstance(value.get("text"), str):
            return [value["text"]]
        return []
    def respond(body):
        system = (body["instructions"] if "instructions" in body else
            body.get("systemInstruction", {}).get("parts", []) if transport.startswith("google")
            else body.get("system") if transport == "anthropic_messages" else
            [entry.get("content") for entry in body.get("messages", body.get("input", []))
                if isinstance(entry, dict) and entry.get("role") in {"system", "developer"}])
        # Exact standalone system identity: the graph prompt itself includes
        # the reviewed workload, so substring matching would misroute the graph.
        if text_blocks(system) == ["Return the reviewed workload fixture."]:
            loads.append(deepcopy(body))
            return _reply(transport)
        graph_calls.append(deepcopy(body))
        if len(graph_calls) == 1:
            return deepcopy(tool)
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
    return respond, graph_calls, loads


def test_responder_distinguishes_original_responses_dto_instructions_from_graph_input():
    from src.application.model_clients.openai_responses_client import OpenAIResponsesClient

    configuration = _config("openai_responses", "http://127.0.0.1:1/v1")
    request = ModelInvocationRequest(system_prompt="Return the reviewed workload fixture.",
        messages=[{"role": "user", "content": "reviewed input"}])
    body = OpenAIResponsesClient()._build_params(configuration, request, {})
    respond, graph_calls, loads = provider_replies("openai_responses", {}, {})
    assert respond(body) == _reply("openai_responses")
    assert len(loads) == 1 and graph_calls == []
    # The graph embeds this literal workload in its complete case prompt;
    # its surrounding text must keep it on the graph branch.
    graph = {"input": [{"role": "system", "content": "Frozen case: " + request.system_prompt}]}
    assert respond(graph)["output"][0]["type"] == "function_call"
    assert graph_calls == [graph] and len(loads) == 1


async def prepare_ai_input(s, tmp_path, models):
    p = assembly(s, tmp_path / "assembly", models)
    descriptor = p.parts.tool_registry.get(KEY)
    descriptor.input_schema = {"type": "object", "properties": {
        "ai_stream_load_ref": AIStreamLoadReference.model_json_schema()}, "required": ["ai_stream_load_ref"]}
    agent = p.parts.agent_registry.list()[0].model_copy(update={"supported_tools": [KEY], "supported_skills": []})
    p.parts.agent_registry = SimpleNamespace(resolve_for_message=lambda *args, **kwargs: agent, list=lambda: [agent])
    p.request.skill_keys = []
    p.request.context = {"requested_tool_keys": [KEY]}
    p.runtime._turn_context_assembly = build_assembly(p.parts)
    asset = await prepare(s, p)
    assert asset.runtime_preparation.initial_state["model_visible_tool_keys"] == [KEY]
    return asset


def ai_load_caps(base=None):
    # Only fixtures that explicitly assemble the SDK domain port advertise it.
    return replace(base if base is not None else result_caps(), ai_stream_load_available=True)


live = pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1" or
    os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="actual isolated PG/MySQL/Redis/RustFS required")


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement(formal_harness, tmp_path, transport, decision,
        after_approved=None, before_approval_claim=None, release_capabilities=None, frozen_sla=None, expected_report_verdict=None,
        sla_receipt_mode="literal", stage_duration_seconds=None):
    arguments, receipt = {}, {"schema_version": 1, "steps": []}
    response_target = []
    with _provider(transport, response_factory=lambda body: response_target[0](body)) as (url, sends):
        configuration = _config(transport, url)
        frozen = workload(formal_harness, configuration, sla=frozen_sla)
        if stage_duration_seconds is not None:
            from src.application.performance.ai_stream_load import AIStreamLoadStage
            frozen = frozen.model_copy(update={"stages": (frozen.stages[0],
                AIStreamLoadStage(concurrency=2, requests=2, duration_seconds=stage_duration_seconds))})
        arguments.update(ai_stream_load_ref={"schema_version": 1, "workload_id": str(frozen.workload_id),
            "plan_sha256": frozen.fingerprint}, _case_action={"item_key": "target"})
        # Capture the now-fixed arguments before any real graph call.
        respond, graph_calls, loads = provider_replies(transport, arguments, receipt)
        response_target.append(respond)
        async with reviewed_case(formal_harness, tmp_path, frozen, activate_newer=True,
                expected_sla_passed=True if frozen_sla is not None else None) as formal:
            async with formal_source(formal_harness, formal, configuration, release_capabilities=release_capabilities) as s:
                prepared = []
                # This fixture assembles the original single-approval ports,
                # not the complete configured generation/repark composition.
                # A verified archive pins identity, never invents extra ports.
                execution_caps = ai_load_caps()
                if release_capabilities is not None:
                    execution_caps = replace(execution_caps, release_reference=release_capabilities.release_reference,
                        dependency_lock_sha256=release_capabilities.dependency_lock_sha256)
                async def prepare_input(models):
                    prepared.append(await prepare_ai_input(s, tmp_path, models))
                    return prepared[-1]
                async with execution(s, configuration, prepare_input=prepare_input, claim_capabilities=execution_caps) as h, evidence_scope(h), tool_scope(h,
                        runtime_port=True, model_key=configuration.key):
                    h.tool_registry.get(KEY).input_schema = deepcopy(prepared[0].runtime_preparation.initial_state[
                        "context_bundle"]["framework_tool_descriptors"][0]["input_schema"])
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
                    assert h.task.runtime_owner.controlled_case_lease.run_item_execution_attempt_id == s.attempt.id
                    pending = await runtime.execute(h.task, executor=worker, resource_id="reviewed-ai-initial",
                        fencing_token=1, capabilities=caps)
                    assert pending.approval_wait_receipt is not None and len(graph_calls) == 1 and loads == []
                    assert (await formal.store.get_item(s.item.id)).status == "waiting_approval"
                    job, = await h.jobs.list_jobs(session_id=s.session.id)
                    assert job.input_payload == arguments and job.status.value == "waiting_approval"
                    checks = [{"name": "completed finite samples", "expected_path_tokens": ["expected_completed_samples"],
                        "operator": "equals", "observations": [{"call_id": job.call_id,
                            "output_path_tokens": ["metrics", "ai_stream", "sample_count"]}]}] if decision == "approved" else []
                    if frozen_sla is not None and decision == "approved" and sla_receipt_mode != "omitted":
                        checks.append({"name": "reviewed AI SLA", "expected_path_tokens": ["expected_ai_sla_passed"],
                            "operator": "equals", "observations": [{"call_id": job.call_id,
                                "output_path_tokens": ["sla_result", "passed"]}]})
                        if sla_receipt_mode == "semantic_pass":
                            checks[-1].update(operator="semantic", verdict="passed", reason="Controlled incorrect model claim.")
                    receipt["steps"] = [{"item_key": "target", "status": "passed" if decision == "approved" else "blocked",
                        "summary": "Finite reviewed sample count; AI SLA remains unfrozen." if frozen_sla is None
                            else "Reviewed finite samples and frozen AI SLA evidence.", "checks": checks, "outputs": {}}]
                    p = SimpleNamespace(s=s, h=h)
                    raw = wire(p, h.task.id)
                    task = await submissions.submit(raw, pending.approval_wait_receipt.batch[0].approval_id,
                        ApprovalDecisionRequest(decision=decision), capabilities=caps)
                    approval_wire = wire(p, task.id)
                    if before_approval_claim is not None:
                        await before_approval_claim(SimpleNamespace(s=s, h=h, continuations=continuations,
                            caps=caps, delivery=approval_wire, sends=sends))
                    task = await continuations.claim(approval_wire, worker_id="reviewed-ai-approval", capabilities=caps)
                    assert task.runtime_owner.controlled_case_lease.run_item_execution_attempt_id == s.attempt.id
                    assert task.runtime_owner.owner_epoch > h.task.runtime_owner.owner_epoch
                    result = await runtime.execute(task, executor=worker, resource_id="reviewed-ai-approval",
                        fencing_token=2, capabilities=caps)
                    (tmp_path / "formal-load-counts.json").write_text(json.dumps({"decision": decision,
                        "transport": transport, "http_requests": len(sends), "graph_requests": len(graph_calls),
                        "load_requests": len(loads), "case_version_id": formal.version.id,
                        "newer_version_id": formal.newer.id, "handler": h.tools._handlers[KEY].__name__,
                        "settlement": result.settlement_receipt.model_dump(mode="json")
                            if result.settlement_receipt is not None else None}, indent=2), encoding="utf-8")
                    assert result.result_asset and result.conversation_response and result.assessment_asset and result.settlement_receipt
                    saved = await formal.store.get_run(s.item.run_id)
                    item = next(row for row in saved.items if row.id == s.item.id)
                    if stage_duration_seconds is not None:
                        actual_job = await h.jobs.get_job(job.id)
                        (tmp_path / "formal-duration-assessment-original.json").write_text(json.dumps({
                            "status": item.status, "output": {key: actual_job.output_payload.get(key) for key in (
                                "status", "verdict", "execution_status", "raw_metrics", "metrics", "sla_result")},
                            "verification_results": [v.model_dump(mode="json") for v in result.assessment_asset.verification_results],
                            "receipt": result.assessment_asset.completion.actual["receipt"]}, indent=2), encoding="utf-8")
                    status = {"fail": "failed", "inconclusive": "blocked"}.get(expected_report_verdict, "passed") if decision == "approved" else "blocked"
                    assert item.status == status and item.result_id == result.settlement_receipt.result_id
                    assert len(saved.results) == 1 and saved.results[0].attempt_id == s.attempt.id
                    job = await h.jobs.get_job(job.id)
                    if frozen_sla is not None and decision == "approved":
                        assert job.output_payload["verdict"] == expected_report_verdict
                        assert job.output_payload["metrics"]["ai_stream_load"]["sla"] == frozen.sla.model_dump(mode="json")
                        verification, = result.assessment_asset.verification_results
                        server_check, = [check for check in verification.metadata["checks"] if check["method"] == "server_sla"]
                        assert server_check["sla_result"] == job.output_payload["sla_result"]
                        assert server_check["status"] == {"pass": "passed", "fail": "failed", "inconclusive": "not_run"}[expected_report_verdict]
                    assert job.status.value == (("partial" if expected_report_verdict == "inconclusive"
                        and stage_duration_seconds is not None else "completed") if decision == "approved" else "denied")
                    assert len(graph_calls) == 2 and len(loads) == (3 if decision == "approved" else 0)
                    ledger = await s.calls.snapshot(s.binding)
                    assert ledger.reserved_calls == len(sends) == (5 if decision == "approved" else 2)
                    assert ledger.actual_tokens == len(sends) * 10 and all(call.phase == "completed" for call in ledger.calls)
                    native = result.graph_outcome.native_terminal.values["messages"]
                    assert messages_to_dict(native[:1]) == prepared[0].graph_input.framework_messages
                    assert messages_to_dict(deserialize_messages(result.state["framework_messages"])) == messages_to_dict(native)
                    assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
                    assert native[2].tool_call_id == native[1].tool_calls[0]["id"]
                    if decision == "approved":
                        source = job.output_payload["ai_stream_load"]["case_source"]
                        assert source["case_version_id"] == formal.version.id != formal.newer.id
                        artifact = load_artifact(job.output_payload)
                        original = await h.policy._evidence._objects.read_object_uri(artifact["path"])
                        (tmp_path / "formal-load-original.json").write_bytes(original["content"])
                        document = json.loads(original["content"])
                        assert document["case_source"] == source
                        measured = document["raw_metrics"]["raw_data"]
                        assert measured["ai_stream_load_v1"]["case_source"] == source
                        assert measured["ai_stream_load_v1"]["planned_sample_count"] == 3
                        assert [stage["concurrency"] for stage in measured["ai_stream_load_v1"]["stages"]] == [1, 2]
                        assert job.output_payload["metrics"]["ai_stream"]["completed_output_tokens"] == 9
                    reader = ControlledCaseResultReader(s.h.tasks, approval_continuations=continuations, capabilities=caps)
                    before = await s.calls.snapshot(s.binding), job, saved
                    assert await settlements.acknowledge_delivery(approval_wire, capabilities=caps,
                        controlled_case_reader=reader) == result.settlement_receipt
                    assert await settlements.acknowledge_delivery(approval_wire, capabilities=caps,
                        controlled_case_reader=reader) == result.settlement_receipt
                    assert before == (await s.calls.snapshot(s.binding), await h.jobs.get_job(job.id), await formal.store.get_run(s.item.run_id))
                    assert len(sends) == (5 if decision == "approved" else 2)
                    (tmp_path / "formal-load-outcome.json").write_text(json.dumps({"decision": decision,
                        "case_version_id": formal.version.id, "newer_version_id": formal.newer.id,
                        "status": item.status, "http_requests": len(sends), "load_requests": len(loads),
                        "actual_tokens": ledger.actual_tokens, "native_messages": messages_to_dict(native),
                        "settlement": result.settlement_receipt.model_dump(mode="json")}, indent=2), encoding="utf-8")
                    if after_approved is not None:
                        assert decision == "approved"
                        await after_approved(SimpleNamespace(s=s, h=h, formal=formal, job=job,
                            measurement=original["content"], plan=frozen, ledger=ledger, sends=sends,
                            approval_delivery=approval_wire, approval_continuations=continuations,
                            settlement_receipt=result.settlement_receipt, capabilities=caps))
