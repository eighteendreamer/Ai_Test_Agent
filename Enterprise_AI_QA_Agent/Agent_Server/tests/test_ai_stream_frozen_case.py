"""Reviewed versions and claimed plan snapshots own the SDK workload."""
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timezone
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.deep_agents import DeepAgentRuntimeError
from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.application.runtime.case_action_binding import bind_case_action
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.schemas.case_management import TestCaseVersionCreateRequest as VersionRequest
from src.schemas.case_planning import CasePlanningPolicy, CasePlanningRequest, CasePlanRunRequest
from src.schemas.model_config import ModelInvocationRequest
from src.schemas.project import ProjectCreateRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import evidence_scope
from tests.test_ai_stream_load_tool import KEY, decide, prepare, resume, tool_scope, load_artifact
from tests.test_case_plan_run_creation import planned
from tests.test_case_planning import active_case, SequenceModel, finish, item
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import governed


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1" or
    os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="actual isolated PG/MySQL/Redis/RustFS required")


@pytest_asyncio.fixture
async def reviewed_domain(tmp_path, monkeypatch):
    from tests import test_agent_task_dispatch

    async with planned(tmp_path, live=True) as domain:
        # The Session FK must refer to the same isolated project catalog.
        # Prepare that catalog before harness creates its Session tables.
        monkeypatch.setattr(test_agent_task_dispatch, "get_settings", lambda: domain[0].settings)
        yield domain


@pytest_asyncio.fixture
async def formal_harness(reviewed_domain, harness):
    harness.reviewed_domain = reviewed_domain
    return harness


@asynccontextmanager
async def fixed_domain(h):
    yield h.reviewed_domain


def workload(h, configuration, *, sla=None):
    models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda key: configuration), h.settings)
    return AIStreamLoadPlan.freeze(model_runtime=models, model_key=configuration.key,
        request=ModelInvocationRequest(system_prompt="Return the reviewed workload fixture.",
            messages=[{"role": "user", "content": "reviewed input"}]),
        stages=(AIStreamLoadStage(concurrency=1, requests=1), AIStreamLoadStage(concurrency=2, requests=2)), sla=sla)


@asynccontextmanager
async def reviewed_case(h, tmp_path, plan, *, activate_newer=False, expected_sla_passed=None):
    async with fixed_domain(h) as (env, store, suites, creator, _, _, _table):
        project = await env.projects.create(ProjectCreateRequest(project_key="ai-stream-reviewed", name="AI stream reviewed"))
        content = {"objective": "Execute only the reviewed SDK workload",
            "ai_stream_load_plan": plan.model_dump(mode="json"), "expected_completed_samples": 3}
        if expected_sla_passed is not None:
            content["expected_ai_sla_passed"] = expected_sla_passed
        bundle = await active_case(env, project, "ai-stream-case", content, mode="performance_testing")
        await env.service.save_policy(project.id, CasePlanningPolicy(action_binding_protocol="case-action-binding-v1"))
        env.service._models = SequenceModel(lambda context: finish(item(context, "ai-stream-case", key="target")))
        fixed = await env.service.create(project.id, CasePlanningRequest(objective=content["objective"],
            candidate_case_ids=[bundle.case.id]))
        assert fixed.status == "planned"
        session = await h.store.get_session(h.session_id)
        session.project_id, session.mode_key = project.id, "performance_testing"
        await h.store.save_session(session)
        h.sessions._project_service = env.projects
        creator._sessions = h.store
        detail = await creator.create(project.id, fixed.id, CasePlanRunRequest(
            creation_key="reviewed-ai-stream", mode_key="performance_testing", session_id=h.session_id))
        claims = await store.claim_items(run_id=detail.run.id, worker_id="frozen-ai-reader", limit=1,
            lease_seconds=300, now=datetime.now(timezone.utc))
        selected, attempt = claims[0]
        await store.start_item(selected.id, attempt.lease_token, datetime.now(timezone.utc))
        detail = await store.get_execution_detail(detail.run.id, selected.id, attempt.id)
        selected = next(row for row in detail.items if row.id == selected.id)
        context = build_agent_case_context(detail, selected, await env.cases.get_version(selected.case_version_id))
        assert context.steps[0].content_json == content
        assert selected.case_version_id == bundle.version.id and selected.status == "running"
        assert next(row for row in detail.attempts if row.id == attempt.id).plan_snapshot_identity is not None
        newer = None
        if activate_newer:
            revised = deepcopy(content)
            revised["ai_stream_load_plan"]["stages"][1]["requests"] = 4
            if plan.sla is not None:
                revised["ai_stream_load_plan"]["sla"]["max_ttft_p95_ms"] = 0 if plan.sla.max_ttft_p95_ms else 60_000
            newer = await env.cases.create_version(bundle.case.id, VersionRequest(content_json=revised,
                execution_notes="A newer version cannot replace the claimed snapshot.",
                source_refs=[{"source_type": "manual", "source_id": "new-reviewed-ai-plan"}],
                model_key="manual", prompt_version="manual-v2", skill_versions={"manual": "v2"}))
            await env.cases.submit_review(bundle.case.id)
            await env.cases.activate(bundle.case.id)
            assert (await env.cases.get_case(bundle.case.id)).active_version_id == newer.id
            assert build_agent_case_context(await store.get_execution_detail(detail.run.id, selected.id, attempt.id),
                selected, await env.cases.get_version(bundle.version.id)) == context
        yield SimpleNamespace(project=project, case=bundle.case, version=bundle.version, context=context,
            item=selected, attempt=attempt, detail=detail, fixed=fixed, store=store, env=env, newer=newer)


def bind_formal(h, formal, *, reference=False):
    h.state["context_bundle"].update(formal.context.runtime_context(), case_execution_managed=True,
        attempt_id=formal.attempt.id)
    if reference:
        h.tool_registry.get(KEY).input_schema = {"type": "object", "properties": {
            "ai_stream_load_ref": {"type": "object"}}, "required": ["ai_stream_load_ref"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_an_independently_approved_payload_cannot_replace_the_reviewed_workload(formal_harness, tmp_path, transport):
    harness = formal_harness
    with _provider(transport) as (url, sends):
        config = _config(transport, url)
        frozen = workload(harness, config)
        async with reviewed_case(harness, tmp_path, frozen) as formal:
            async with governed(harness, config, project_id=formal.project.id) as h, evidence_scope(h), tool_scope(h):
                bind_formal(h, formal)
                changed = frozen.model_dump(mode="json")
                changed["stages"][1]["requests"] = 4
                arguments = {"ai_stream_load_plan": changed, "_case_action": {"item_key": "target"}}
                await prepare(h, arguments=arguments)
                await decide(h)
                rejected = False
                try:
                    await resume(h)
                except DeepAgentRuntimeError as exc:
                    rejected = isinstance(exc.__cause__, FrameworkApprovalRecoveryRequired)
                finally:
                    ledger = await h.calls.snapshot(h.binding)
                    (tmp_path / "reviewed-workload-drift.json").write_text(json.dumps({
                        "reviewed_version_id": formal.version.id, "reviewed_content_hash": formal.version.content_hash,
                        "reviewed_workload": frozen.model_dump(mode="json"), "approved_payload": arguments,
                        "rejected": rejected, "http_requests": len(sends), "reserved_calls": ledger.reserved_calls},
                        indent=2), encoding="utf-8")
                assert rejected and sends == [], "Approved tool parameters replaced the pinned reviewed case"


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_reference_consumes_claimed_version_even_after_a_new_version_is_active(formal_harness, tmp_path, transport):
    harness = formal_harness
    with _provider(transport) as (url, sends):
        config = _config(transport, url)
        frozen = workload(harness, config)
        async with reviewed_case(harness, tmp_path, frozen, activate_newer=True) as formal:
            async with governed(harness, config, project_id=formal.project.id) as h, evidence_scope(h), tool_scope(h):
                bind_formal(h, formal, reference=True)
                reference = {"schema_version": 1, "workload_id": str(frozen.workload_id), "plan_sha256": frozen.fingerprint}
                arguments = {"ai_stream_load_ref": reference, "_case_action": {"item_key": "target"}}
                await prepare(h, arguments=arguments)
                saved = await h.jobs.get_job(h.proposal.job.id)
                assert saved.input_payload == arguments and "ai_stream_load_plan" not in saved.input_payload
                assert saved.metadata["case_action_binding"]["run_item_id"] == formal.item.id
                await decide(h)
                result = await resume(h)
                job = await h.jobs.get_job(saved.id)
                assert job.status.value == "completed" and len(sends) == 3
                assert job.output_payload["ai_stream_load"]["plan_sha256"] == frozen.fingerprint
                assert job.output_payload["ai_stream_load"]["case_source"]["case_version_id"] == formal.version.id
                assert job.output_payload["ai_stream_load"]["case_source"]["run_item_id"] == formal.item.id
                assert job.output_payload["metrics"]["ai_stream"]["completed_output_tokens"] == 9
                assert result.state["context_bundle"]["case_execution"] == formal.context.execution_json()
                assert await formal.env.cases.get_version(formal.version.id) == formal.version
                assert formal.newer.id != formal.item.case_version_id
                assert (await formal.store.get_item(formal.item.id)).result_id is None
                source = job.output_payload["ai_stream_load"]["case_source"]
                artifact = load_artifact(job.output_payload)
                original = await h.policy._evidence._objects.read_object_uri(artifact["path"])
                (tmp_path / "reviewed-workload-original.json").write_bytes(original["content"])
                recorded = json.loads(original["content"])
                assert recorded["case_source"] == source
                assert recorded["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["case_source"] == source
                (tmp_path / "reviewed-case-pin.json").write_text(json.dumps({
                    "reviewed_version_id": formal.version.id, "active_newer_version_id": formal.newer.id,
                    "reference": reference, "source": source,
                    "claim_pin": next(entry for entry in formal.detail.attempts
                        if entry.id == formal.attempt.id).plan_snapshot_identity.model_dump(mode="json"),
                    "http_requests": len(sends)}, indent=2), encoding="utf-8")
                # The boundary under test consumes a claimed context. It does
                # not substitute for controlled dual-lease task settlement.


@pytest.mark.asyncio
async def test_reference_identity_and_owned_source_reject_ambiguous_or_missing_inputs(formal_harness, tmp_path):
    from src.application.performance.ai_stream_load import resolve_ai_stream_load_plan

    h = formal_harness
    configuration = _config("openai_chat_completions", "http://127.0.0.1:1/v1")
    frozen = workload(h, configuration)
    async with reviewed_case(h, tmp_path, frozen) as formal:
        bundle = {**formal.context.runtime_context(), "case_execution_managed": True, "attempt_id": formal.attempt.id}
        reference = {"schema_version": 1, "workload_id": str(frozen.workload_id), "plan_sha256": frozen.fingerprint}
        wire = {"ai_stream_load_ref": reference, "_case_action": {"item_key": "target"}}
        binding = bind_case_action(bundle=bundle, arguments=wire, session_id=h.session_id, turn_id="read-only-source")
        arguments = {"ai_stream_load_ref": reference}
        resolved, source = resolve_ai_stream_load_plan(arguments, bundle=bundle, binding=binding)
        assert resolved == frozen and source["case_version_id"] == formal.version.id
        changed_reference = []
        for name, changes in (("wrong_sha", {"plan_sha256": "0" * 64}),
                ("wrong_workload", {"workload_id": str(uuid4())}), ("future_version", {"schema_version": 2}),
                ("bool_version", {"schema_version": True}), ("unknown_field", {"target": "PRIVATE_REF_INPUT"})):
            changed_reference.append((name, {"ai_stream_load_ref": {**reference, **changes}}, bundle, binding))
        changed_context = deepcopy(bundle)
        changed_context["case_execution"]["steps"][0]["content_json"]["ai_stream_load_plan"]["stages"][1]["requests"] = 4
        missing_source = deepcopy(bundle)
        missing_source["case_execution"]["steps"][0]["content_json"].pop("ai_stream_load_plan")
        missing_binding = bind_case_action(bundle=missing_source, arguments=wire,
            session_id=h.session_id, turn_id="read-only-source")
        variants = changed_reference + [
            ("inline", {"ai_stream_load_plan": frozen.model_dump(mode="json")}, bundle, binding),
            ("inline_and_ref", {**arguments, "ai_stream_load_plan": frozen.model_dump(mode="json")}, bundle, binding),
            ("no_context", arguments, {}, None), ("no_binding", arguments, bundle, None),
            ("foreign_item", arguments, bundle, binding.model_copy(update={"item_key": "foreign"})),
            ("foreign_run", arguments, bundle, binding.model_copy(update={"run_id": "foreign"})),
            ("wrong_phase", arguments, bundle, binding.model_copy(update={"phase": "before"})),
            ("context_changed", arguments, changed_context, binding),
            ("source_missing", arguments, missing_source, missing_binding)]
        for name, inputs, fixed, owned in variants:
            with pytest.raises(ValueError):
                resolve_ai_stream_load_plan(inputs, bundle=fixed, binding=owned)
        assert len(variants) == 14
        source["case_version_id"] = "caller-mutated"
        assert resolve_ai_stream_load_plan(arguments, bundle=bundle, binding=binding)[1]["case_version_id"] == formal.version.id
