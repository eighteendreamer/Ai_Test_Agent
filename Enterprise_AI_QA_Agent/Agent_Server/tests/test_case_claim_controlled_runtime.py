"""The domain claim consumes the original controlled-case reservation."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.runtime.case_action_binding import CaseActionClaimUnavailable
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.application.test_cases.planning_service import CasePlanningService
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import framework_owner_scope
from src.runtime.postgres_case_action_admission import PostgresCaseActionAdmission
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.schemas.tool_runtime import ModelToolCall
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_executor import execution, executor
from tests.test_controlled_case_graph import business_bridge
from tests.test_controlled_case_runtime import assembly, prepare
from tests.test_framework_chat_models import _config, _provider, _tool_reply
from tests.test_live_postgres_concurrency import _drop_tables
from test_legacy_case_environment_claim import claim_after_lock_expiry


@pytest.fixture(autouse=True)
def frozen_policy(prepare_domain, monkeypatch, request):
    # The existing formal fixture's configuration/planner are controlled
    # sources. Freeze these flags before its real plan/run/admission exists.
    original = CasePlanningService.get_policy
    async def configured(self, project_id):
        config = await original(self, project_id)
        return config.model_copy(update={"policy": config.policy.model_copy(update={
            "action_binding_protocol": "case-action-binding-v1",
            "action_admission_protocol": "case-action-admission-v1", **getattr(request, "param", {})})})
    monkeypatch.setattr(CasePlanningService, "get_policy", configured)


@pytest.mark.asyncio
async def test_official_controlled_graph_claim_uses_original_reservation_without_legacy_checkpoint(formal_case, tmp_path):
    s = formal_case
    reply = _tool_reply("openai_chat_completions")
    reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({
        "path": "main.py", "_case_action": {"item_key": s.item.plan_item_key}})
    with _provider("openai_chat_completions", first_reply=reply) as (url, requests):
        async def prepared(models):
            return await prepare(s, assembly(s, tmp_path/"assembly", models))
        async with execution(s, _config("openai_chat_completions", url), prepare_input=prepared) as h:
            assert s.asset.context.action_admission_protocol == "case-action-admission-v1"
            original_asset = deepcopy(s.asset.model_dump(mode="json"))
            effects = []
            async with business_bridge(h, effects, approval_required=False) as bridge:
                admission = PostgresCaseActionAdmission(runs=s.d.runs, jobs=bridge.jobs._store)
                bridge.jobs._case_action_admission = admission
                try:
                    await admission.initialize()
                    result = await ControlledCaseRuntime(runtime_service=bridge.runtime).execute(
                        h.task, executor=executor(s,h), resource_id="domain-claim-controlled", fencing_token=1)
                    job, = await bridge.jobs.list_jobs(session_id=s.session.id)
                    assert job.status.value == "completed" and len(effects) == 1 and len(requests) == 2
                    assert job.metadata["case_action_admission"]["decision"] == "no_fixed_environment"
                    assert "case_environment_check" not in job.metadata
                    assert result.graph_outcome.native_terminal is not None
                    assert s.asset.model_dump(mode="json") == original_asset
                    attempt = await s.d.runs.get_latest_attempt(s.item.id)
                    assert attempt.checkpoint_key == "controlled_case_admission"
                    assert (await s.d.runs.get_run(s.item.run_id)).results == []
                finally:
                    _drop_tables(s.h.settings, [admission.consumption.table,
                        bridge.jobs._store.effect_evidence.table, admission.operations.table])


@pytest.mark.asyncio
@pytest.mark.parametrize("frozen_policy",[{"operation_protocol":"case-operation-v1"}],indirect=True)
async def test_controlled_operation_alias_rechecks_owner_after_original_job_wait(formal_case,tmp_path):
    s=formal_case
    with _provider("openai_chat_completions") as (url,requests):
        async def prepared(models):
            return await prepare(s,assembly(s,tmp_path/"assembly",models))
        async with execution(s,_config("openai_chat_completions",url),prepare_input=prepared) as h:
            await s.h.tasks.begin(h.task,resource_id="domain-claim-owner-wait",fencing_token=1)
            effects=[]
            async with business_bridge(h,effects,approval_required=False) as bridge:
                admission=PostgresCaseActionAdmission(runs=s.d.runs,jobs=bridge.jobs._store)
                bridge.jobs._case_action_admission=admission
                try:
                    await admission.initialize()
                    context=ToolExecutionContext(session_id=s.session.id,turn_id=s.binding.turn_id,
                        trace_id="controlled-owner-lock",user_message=s.asset.context.objective,
                        normalized_input=s.asset.context.objective,
                        context_bundle={**s.asset.context.runtime_context(),"case_execution_managed":True,
                            "attempt_id":s.attempt.id})
                    tool=bridge.runtime._tool_registry.get("inspect_source")
                    request=ModelToolCall(id="owner-origin",name=tool.key,arguments={"path":"main.py",
                        "_case_action":{"item_key":s.item.plan_item_key,"operation_key":"inspect.original"}})
                    with framework_owner_scope(h.task.runtime_owner):
                        origin=await bridge.jobs.create_job(tool=tool,call_id=request.id,session_id=context.session_id,
                            turn_id=context.turn_id,trace_id=context.trace_id,input_payload=request.arguments,
                            metadata=context.bind_call(request).job_metadata())
                        origin=await bridge.jobs.claim_execution(origin.id,context_bundle=context.context_bundle)
                        alias_request=request.model_copy(update={"id":"owner-alias"},deep=True)
                        alias=await bridge.jobs.create_job(tool=tool,call_id=alias_request.id,session_id=context.session_id,
                            turn_id=context.turn_id,trace_id=context.trace_id,input_payload=alias_request.arguments,
                            metadata=context.bind_call(alias_request).job_metadata())
                        def expire(cur,deadline):
                            cur.execute(f"UPDATE {runtime_owner_table(s.h.settings)} SET expires_at=%s WHERE binding_id=%s",
                                (deadline,s.binding.binding_id))
                        table=s.h.settings.database.postgres_tool_job_table
                        entry=await s.d.runs.get_item(s.item.id)
                        outcome,_=await claim_after_lock_expiry(settings=s.h.settings,runs=s.d.runs,entry=entry,
                            lock_sql=f"SELECT id FROM {table} WHERE id=%s FOR UPDATE",lock_parameters=(origin.id,),
                            waiting_query=f"%{table}%FOR UPDATE%",expire=expire,
                            execute=lambda:bridge.runtime._tool_runtime_service.execute(tool,alias_request,
                                replace(context,tool_job_id=alias.id)),unchanged=lambda:not effects)
                    assert isinstance(outcome,CaseActionClaimUnavailable)
                    assert await bridge.jobs.get_job(alias.id)==alias
                    assert await bridge.jobs.get_job(origin.id)==origin
                    assert await s.d.runs.get_item(s.item.id)==entry and not requests and not effects
                    with postgres_connect(s.h.settings) as conn,conn.cursor() as cur:
                        cur.execute(f"SELECT clock_timestamp()<%s AS active",(entry.lease_expires_at,))
                        assert cur.fetchone()["active"],"Only the framework owner, not the RunItem, must expire"
                finally:
                    _drop_tables(s.h.settings,[admission.consumption.table,
                        bridge.jobs._store.effect_evidence.table,admission.operations.table])
