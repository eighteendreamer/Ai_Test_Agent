"""Native approval -> original ToolJob -> SDK load -> original output journal."""
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
import traceback
from types import SimpleNamespace
from uuid import uuid4

import pytest
from deepagents import create_deep_agent
from langchain.agents.middleware import HumanInTheLoopMiddleware
from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

from src.application.deep_agents.native_interrupts import collect_pending_tool_interrupts
from src.application.deep_agents import DeepAgentRuntimeAdapter
from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.permissions.permission_service import PermissionService
from src.application.performance.perf_runner_service import PerfRunnerService
from src.application.runtime.runtime_service import RuntimeService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.core.config import get_settings
from src.registry.tools import ToolRegistry
from src.runtime.control import RuntimeControlRegistry
from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
from src.runtime.framework_approval_projection import FrameworkApprovalProjection
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.session import ApprovalDecisionRequest, SessionStatus
from src.schemas.tool_job import ToolJobStatus
from src.schemas.tool_runtime import ModelToolCall
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import evidence_scope, freeze
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_checkpoint_fencing import config
from tests.test_framework_model_policy import governed
from tests.test_framework_tool_bridge import Model, state_for
from tests.test_live_postgres_concurrency import _drop_tables
from tests.test_runtime_binding_persistence import make_command


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="actual PG/Redis/RustFS required")
KEY = "performance-test-runner"


def load_artifact(output):
    assert [row["type"] for row in output["artifacts"]] == ["ai_stream_load_json",
        "performance_report_markdown", "performance_report_html", "performance_metrics_json"]
    return output["artifacts"][0]


@asynccontextmanager
async def tool_scope(h, *, runtime_port=False, model_key=None, table_names=None):
    suffix = uuid4().hex
    h.settings.database.postgres_tool_job_table, h.settings.database.postgres_tool_artifact_table = table_names or (
        "ai_load_job_" + suffix, "ai_load_artifact_" + suffix)
    h.job_store = PostgresToolJobStore(h.settings)
    await h.job_store.initialize()
    h.jobs = ToolJobService(h.job_store)
    try:
        h.tool_registry = ToolRegistry()
        # This isolated registry exposes the future internal handler shape only.
        # Production registry and handler assembly remain unchanged.
        h.tool_registry.get(KEY).input_schema = {"type": "object", "properties": {
            "ai_stream_load_plan": {"type": "object"}}, "required": ["ai_stream_load_plan"]}
        h.runner = PerfRunnerService(h.settings, model_runtime_service=h.models, tool_job_service=h.jobs)
        objects = h.policy._evidence._objects
        h.returned_outputs = []
        original_store = objects.store_output_artifacts
        async def capture(output, **kwargs):
            h.returned_outputs.append(deepcopy(output))
            return await original_store(output, **kwargs)
        objects.store_output_artifacts = capture
        ports = {"ai_stream_load_runner": h.runner} if runtime_port else {}
        h.tools = ToolRuntimeService(tool_job_service=h.jobs, artifact_storage_service=objects, **ports)
        if not runtime_port:
            h.tools._handlers[KEY] = h.runner.handle_ai_stream_load
        h.projector = FrameworkApprovalProjection(h.settings, sessions=h.store, jobs=h.jobs)
        h.continuation = FrameworkApprovalContinuation(h.settings, sessions=h.store, jobs=h.jobs)
        async def resolve_model(_key):
            return Model(responses=[AIMessage(id="ai-load-final", content="finished")])
        h.runtime = RuntimeService(graph=None, model_runtime_service=h.models, tool_runtime_service=h.tools,
            tool_registry=h.tool_registry, runtime_control=RuntimeControlRegistry(), permission_service=PermissionService(),
            tool_job_service=h.jobs, framework_approval_projection=h.projector,
            framework_approval_continuation=h.continuation,
            deep_agent_runtime_adapter=DeepAgentRuntimeAdapter(model_resolver=resolve_model,
                checkpointer_factory=h.provider.open),
            deep_agent_enabled=True, deep_agent_governed_tools_enabled=True)
        h.state = state_for(h)
        h.state.update(mode_key="performance_testing", available_tool_keys=[KEY], model_visible_tool_keys=[KEY],
            selected_model_key=model_key or h.request.model_key)
        h.records = []
        yield h
    finally:
        objects = h.policy._evidence._objects
        owned = set()
        for job in await h.jobs.list_jobs(session_id=h.session_id):
            for artifact in job.output_payload.get("artifacts", []):
                path = artifact.get("path", "")
                if path.startswith("rustfs://"):
                    owned.add(path)
        for artifact in await h.jobs.list_artifacts(session_id=h.session_id):
            if artifact.path.startswith("rustfs://"):
                owned.add(artifact.path)
        # Named process-test tables and objects belong to the parent fixture.
        if table_names is None:
            for uri in owned:
                await objects.delete_object_uri(uri)
            _drop_tables(h.settings, [h.settings.database.postgres_tool_artifact_table,
                h.settings.database.postgres_tool_job_table])


async def graph(h, saver, responses):
    wrapped, gates = await h.runtime._build_deep_agent_business_tools(state=h.state, tool_records=h.records)
    return create_deep_agent(model=Model(responses=responses), tools=wrapped, checkpointer=saver,
        middleware=[HumanInTheLoopMiddleware(interrupt_on=gates, interrupt_mode="per_call")])


async def prepare(h, plan=None, *, arguments=None):
    if arguments is None:
        arguments = {"ai_stream_load_plan": plan.model_dump(mode="json")}
    h.source = AIMessage(id="ai-load-source", content="", tool_calls=[{
        "name": KEY, "args": arguments, "id": "ai-load-call", "type": "tool_call"}])
    h.input = HumanMessage(id="ai-load-input", content="Run the frozen local SDK workload.")
    with framework_owner_scope(h.owner.runtime_owner):
        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            agent = await graph(h, saver, [h.source, AIMessage(id="ai-load-final", content="finished")])
            initial = await agent.ainvoke({"messages": [h.input]}, config(h), durability="sync")
            assert len(initial["__interrupt__"]) == 1
            native, = await collect_pending_tool_interrupts(agent, saver, config(h))
            proposal = h.runtime._tool_governance_service.prepare_framework_approval(
                h.binding, native, h.runtime._deep_agent_governance_context(h.state))
            h.proposal = await h.projector.project(h.owner.runtime_owner, proposal)
    return arguments


async def decide(h, decision="approved"):
    session = await h.store.get_session(h.session_id)
    state = h.runtime._state_from_graph_data(session, h.state, {})
    state["context_bundle"].update(checkpoint_namespace=h.binding.checkpoint_namespace, deep_agent_harness="deepagents")
    state["pending_approvals"] = [h.proposal.approval.model_dump(mode="python")]
    previous_records = list(state["tool_results"])
    state["tool_results"].append({"call_id": h.proposal.job.call_id, "job_id": h.proposal.job.id,
        "tool_key": KEY, "tool_name": h.proposal.job.tool_name, "status": "waiting_approval",
        "summary": h.proposal.approval.reason, "input": h.proposal.link.arguments, "output": {},
        "approval_id": h.proposal.approval.id, "trace_id": "ai-load-approval"})
    from src.application.runtime.tool_messages import build_runtime_tool_messages
    from src.schemas.framework_tool_projection import TOOL_PROJECTION_VERSION_KEY

    if state["context_bundle"].get(TOOL_PROJECTION_VERSION_KEY) == 3:
        # Mirror the production first waiting projection. Once opted into v3,
        # this fixture must freeze a slot alongside every waiting record, before
        # saving the pending Turn; resume cannot reconstruct that original later.
        state["tool_messages"] = build_runtime_tool_messages(state["turn_id"], state["tool_results"],
            binding_id=h.binding.binding_id, previous_records=previous_records,
            previous_messages=state["tool_messages"], require_original=True)
    pending = h.runtime._build_pending_turn(state, stage="waiting_approval")
    def wait(metadata, status):
        metadata["pending_turn"] = pending
        metadata["control"] = {"control_state": "waiting_approval"}
    assert await h.store.update_status_and_mutate_metadata(h.session_id,
        status=SessionStatus.waiting_approval, mutate=wait, turn_lease_token=h.owner.lease_token)
    await h.tasks.finish(h.owner, status="completed", result_status="waiting_approval")
    session = await h.store.get_session(h.session_id)
    command = make_command(h, h.binding).model_copy(update={"operation": "approval_resume",
        "reference_id": h.proposal.approval.id, "project_id": session.project_id})
    task = await h.tasks.submit_approval_v2(command, h.proposal.approval.id,
        ApprovalDecisionRequest(decision=decision, reason="owned loopback load acceptance"))
    h.owner = await h.tasks.claim(task.id, worker_id="ai-load-approval", expected_binding=h.binding)
    await h.tasks.begin(h.owner, resource_id="ai-load-approval", fencing_token=2)
    await h.tasks.renew_framework_execution(h.owner, 120)


async def resume(h):
    with framework_owner_scope(h.owner.runtime_owner):
        return await h.runtime.resume_framework_approval(await h.store.get_session(h.session_id),
            h.owner.reference_id, h.owner.input["decision_id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_native_approval_executes_frozen_plan_and_terminal_job_replays_without_sdk(harness, tmp_path, transport):
    with _provider(transport) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h), tool_scope(h):
            plan = freeze(h)
            arguments = await prepare(h, plan)
            saved = await h.jobs.get_job(h.proposal.job.id)
            assert saved.status == ToolJobStatus.waiting_approval and saved.input_payload == arguments
            assert sends == [] and (await h.calls.snapshot(h.binding)).reserved_calls == 0
            await decide(h)
            result = await resume(h)
            saved = await h.jobs.get_job(saved.id)
            assert saved.status == ToolJobStatus.completed and len(sends) == 3
            assert saved.input_payload == arguments
            assert saved.output_payload["metrics"]["ai_stream"]["sample_count"] == 3
            assert saved.output_payload["ai_stream_load"]["plan_sha256"] == plan.fingerprint
            assert saved.metadata["tool_output_observation"]["output_hash"] == h.jobs._output_hash(h.returned_outputs[0])
            artifact = load_artifact(saved.output_payload)
            assert artifact["path"].startswith("rustfs://") and artifact["type"] == "ai_stream_load_json"
            stored = await h.policy._evidence._objects.read_object_uri(artifact["path"])
            original = json.loads(stored["content"].decode("utf-8"))
            assert original["tool_job_id"] == saved.id and original["binding_id"] == h.binding.binding_id
            assert original["plan_sha256"] == plan.fingerprint
            assert original["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["planned_sample_count"] == 3
            native = deserialize_messages(result.state["framework_messages"])
            assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
            assert messages_to_dict(native[:2]) == messages_to_dict([h.input, h.source])
            assert native[2].tool_call_id == "ai-load-call" and native[-1].content == "finished"
            assert messages_to_dict(native[-1:]) == messages_to_dict([AIMessage(id="ai-load-final", content="finished")])
            before = await h.calls.snapshot(h.binding)
            continued = await h.continuation.prepare(h.owner.runtime_owner, h.owner.reference_id,
                h.owner.input["decision_id"])
            assert continued.continue_from_checkpoint and continued.receipt.state == "delivered"
            assert continued.receipt.applied_at is not None and continued.job.id == saved.id
            fresh = ToolRuntimeService(tool_job_service=h.jobs)  # Has no SDK load handler.
            fresh._handlers[KEY] = lambda *_: pytest.fail("Terminal ToolJob re-executed the load")
            context = ToolExecutionContext(session_id=h.session_id, turn_id=h.binding.turn_id, trace_id="load-replay",
                user_message="restore", normalized_input="restore", context_bundle={}, tool_job_id=saved.id)
            with framework_owner_scope(h.owner.runtime_owner):
                restored = await fresh.execute(h.tool_registry.get(KEY),
                    ModelToolCall(id=saved.call_id, name=KEY, arguments=arguments), context)
            artifacts = await h.jobs.list_artifacts(tool_job_id=saved.id)
            downloads = [{"artifact_id": item.id, "label": item.label or item.path,
                "artifact_type": item.artifact_type,
                "url": f"/api/v1/sessions/{h.session_id}/artifacts/{item.id}/content"} for item in artifacts]
            expected_output = {**saved.output_payload, "download_urls": downloads,
                "download_markdown": "\n".join(f"[点击下载 {item['label']}]({item['url']})" for item in downloads)}
            assert restored.status == "completed" and restored.output == expected_output
            assert len(sends) == 3 and await h.calls.snapshot(h.binding) == before
            (tmp_path / "original-load-artifact.json").write_text(json.dumps(original, indent=2), encoding="utf-8")
            exported = saved.model_dump(mode="json")
            exported["metadata"] = {key: exported["metadata"][key] for key in (
                "framework_binding_id", "framework_execution_owner", "framework_tool_activity", "tool_output_observation")
                if key in exported["metadata"]}
            contains_authority = "execution_owner_token" in exported["metadata"]
            assert not contains_authority, "Diagnostic export retains execution authority"
            (tmp_path / "settled-tool-job.json").write_text(json.dumps(exported, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["pass", "fail"])
async def test_original_sdk_handler_preserves_reviewed_sla_in_measurement_report_and_history(harness, tmp_path, expected):
    from src.application.performance.ai_stream_load import AIStreamLoadPlan
    from src.application.performance.ai_stream_history import prepare_ai_stream_history

    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h), tool_scope(h):
            plan = AIStreamLoadPlan.model_validate({**freeze(h).model_dump(mode="json"), "sla": {
                "schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
                "max_ttft_p95_ms": 60_000 if expected == "pass" else 0}})
            arguments = await prepare(h, plan)
            assert sends == []
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            output = job.output_payload
            assert job.status == ToolJobStatus.completed and job.input_payload == arguments
            assert output["run_intent"] == "regression" and output["verdict"] == expected
            assert output["sla_result"]["scope"] == "ai_stream_stages"
            assert output["sla_result"]["passed"] is (expected == "pass")
            assert output["metrics"]["ai_stream_load"]["sla"] == plan.sla.model_dump(mode="json")
            artifact = load_artifact(output)
            measurement = (await h.policy._evidence._objects.read_object_uri(artifact["path"]))["content"]
            original = json.loads(measurement)
            load = original["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
            assert load["schema_version"] == 2 and load["sla"] == plan.sla.model_dump(mode="json")
            assert load["plan_sha256"] == plan.fingerprint
            before = await h.calls.snapshot(h.binding)
            # Pure projection after the actual original Job/store/SDK return;
            # API project authorization and DB history writes have separate tests.
            row = prepare_ai_stream_history(job, measurement, project_id=str(uuid4()))
            assert row["verdict"] == expected and row["run_intent"] == "regression"
            assert row["metrics"] == output["metrics"]
            assert await h.calls.snapshot(h.binding) == before and len(sends) == 3
            (tmp_path / "sla-original-measurement.json").write_bytes(measurement)
            (tmp_path / "sla-original-output.json").write_text(json.dumps(output, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["denied", "approved"])
async def test_denial_or_configuration_drift_preserves_approved_input_without_a_send(harness, decision):
    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h), tool_scope(h):
            arguments = await prepare(h, freeze(h))
            if decision == "approved":
                h.registry.current = h.registry.current.model_copy(update={"temperature": .8})
            await decide(h, decision)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            assert job.input_payload == arguments and sends == []
            assert job.status == (ToolJobStatus.denied if decision == "denied" else ToolJobStatus.partial)
            assert (await h.calls.snapshot(h.binding)).reserved_calls == 0
            if decision == "approved":
                assert job.output_payload["metrics"]["ai_stream"]["unknown_count"] == 1
            else:
                assert job.started_at is None and job.completed_at is not None
            applied = await h.continuation.prepare(h.owner.runtime_owner, h.owner.reference_id, h.owner.input["decision_id"])
            assert applied.receipt.applied_at is not None and applied.receipt.state == "delivered"


@pytest.mark.asyncio
async def test_original_output_journal_recovers_artifact_delivery_failure_without_another_load(harness, monkeypatch):
    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h), tool_scope(h):
            arguments = await prepare(h, freeze(h))
            await decide(h)
            async def unavailable(*args, **kwargs):
                raise OSError("controlled object delivery failure")
            monkeypatch.setattr(h.policy._evidence._objects, "store_output_artifacts", unavailable)
            await resume(h)
            saved = await h.jobs.get_job(h.proposal.job.id)
            assert saved.status == ToolJobStatus.partial and len(sends) == 3
            assert "tool_output_observation" in saved.metadata
            assert saved.output_payload["metrics"]["ai_stream"]["sample_count"] == 3
            before = await h.calls.snapshot(h.binding)
            fresh = ToolRuntimeService(tool_job_service=h.jobs)
            fresh._handlers[KEY] = lambda *_: pytest.fail("Observed load output was executed again")
            with framework_owner_scope(h.owner.runtime_owner):
                record = await fresh.execute(h.tool_registry.get(KEY), ModelToolCall(
                    id=saved.call_id, name=KEY, arguments=arguments), ToolExecutionContext(
                    session_id=h.session_id, turn_id=h.binding.turn_id, trace_id="load-output-recovery",
                    user_message="restore", normalized_input="restore", context_bundle={}, tool_job_id=saved.id))
            assert record.status == "partial" and record.output["metrics"] == saved.output_payload["metrics"]
            assert len(sends) == 3 and await h.calls.snapshot(h.binding) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["arguments", "call", "session", "turn", "unclaimed", "unbound"])
async def test_handler_rejects_foreign_or_unclaimed_frozen_job_before_sdk(harness, mismatch):
    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h), tool_scope(h):
            arguments = await prepare(h, freeze(h))
            await decide(h)
            context = ToolExecutionContext(session_id=h.session_id, turn_id=h.binding.turn_id, trace_id="load-negative",
                user_message="frozen", normalized_input="frozen", context_bundle={},
                tool_job_id=h.proposal.job.id, call_id=h.proposal.job.call_id, tool_key=KEY)
            changed = deepcopy(arguments)
            if mismatch == "arguments":
                changed["ai_stream_load_plan"]["stages"][0]["requests"] = 2
            elif mismatch in {"call", "session", "turn"}:
                setattr(context, f"{mismatch}_id", "foreign")
            if mismatch == "unbound":
                with pytest.raises(RuntimeError, match="owner-bound"):
                    await h.runner.handle_ai_stream_load(changed, context)
            else:
                with framework_owner_scope(h.owner.runtime_owner):
                    if mismatch != "unclaimed":
                        assert await h.jobs.claim_execution(h.proposal.job.id) is not None
                    error = ContinuationLeaseLostError if mismatch == "unclaimed" else ValueError
                    with pytest.raises(error):
                        await h.runner.handle_ai_stream_load(changed, context)
            assert sends == [] and (await h.calls.snapshot(h.binding)).reserved_calls == 0


def test_production_handler_still_uses_original_http_mode():
    tools = ToolRuntimeService()
    assert tools._handlers[KEY].__name__ == "_run_performance_test_runner"
    assert tools._ai_stream_load_runner is None
    assert not {"ai_stream_load_ref", "ai_stream_load_plan"}.intersection(
        ToolRegistry().get(KEY).input_schema["properties"])


@pytest.mark.asyncio
async def test_malformed_frozen_plan_error_does_not_publish_private_input(caplog):
    probe = "PRIVATE_FROZEN_LOAD_INPUT"
    arguments = {"ai_stream_load_plan": {"request_json": probe}}
    job = SimpleNamespace(id="malformed-load", tool_key=KEY, call_id="malformed-call",
        session_id="malformed-session", turn_id="malformed-turn", input_payload=arguments)
    class Jobs:
        async def assert_dispatch_authority(self, _job_id): pass
        async def get_job(self, _job_id): return job
    runner = PerfRunnerService(get_settings(), tool_job_service=Jobs())
    context = ToolExecutionContext(session_id=job.session_id, turn_id=job.turn_id, trace_id="malformed-load",
        user_message="validate", normalized_input="validate", context_bundle={},
        tool_job_id=job.id, call_id=job.call_id, tool_key=KEY)
    with framework_owner_scope(SimpleNamespace(binding=SimpleNamespace(binding_id="malformed-binding"))):
        with pytest.raises(ValueError) as rejected:
            await runner.handle_ai_stream_load(arguments, context)
    rendered = "".join(traceback.format_exception(rejected.type, rejected.value, rejected.tb))
    assert probe not in rendered + caplog.text
    assert str(rejected.value) == "AI stream load ToolJob plan is invalid"
