"""Real post-start confirmation change through the original approval/Agent graph."""
from html import unescape
import json
import os
from pathlib import Path

import pytest

from test_business_applicability import decisions_environment,decision_request,save_decision_evidence
from test_business_environment_admission import agent_runtime
from test_agent_case_session import ControlledAgent
from test_case_planning import SequenceModel,finish,item
from test_business_planning import selection
from test_requirement_execution import retention_http
from test_requirement_reviews import LIVE
from src.runtime.postgres_business_planning import PostgresBusinessPlanning
from src.application.test_runs.plan_run_service import CasePlanRunService
from src.application.test_runs.agent_case_context import build_agent_case_context
from src.application.test_runs.agent_case_execution import AgentCaseApprovalWait
from src.schemas.case_planning import CasePlanningRequest,CasePlanRunRequest
from src.schemas.model_config import ModelInvocationResult
from src.schemas.tool_runtime import ModelToolCall
from src.schemas.run_management import RunItemLeaseRequest,RunItemApprovalWaitRequest
from src.schemas.session import ApprovalDecisionRequest,ToolApprovalStatus
from src.application.runtime.case_action_binding import CaseActionClaimUnavailable


class PendingRuleAgent(ControlledAgent):
    async def invoke(self,key,request):
        self.requests.append(request)
        section = next(s for s in request.system_prompt_sections if s.key == "frozen_case_execution")
        frozen = json.loads(unescape(section.content.split("\n",1)[1].split("\n</untrusted_content>",1)[0]))
        assert frozen["environment_admission"]["decision"] == "no_explicit_invalid"
        assert len(frozen["steps"]) == 1 and frozen["steps"][0]["phase"] == "case"
        if not any(m.get("role") == "tool" for m in request.messages):
            path = frozen["business_environment"]["snapshot"]["configuration"]["payload"]["base_url"]+"/rule"
            return ModelInvocationResult(text="读取固定版本实际规则",tool_calls=[ModelToolCall(
                id="pending-rule",name="api-test-runner",arguments={"worker_action":"execute_task",
                    "task":{"task_id":"pending-rule","method":"GET","path":path}})],
                response_summary={"mode":"ok","finish_reason":"tool_calls"})
        return ModelInvocationResult(text=json.dumps({"schema_version":1,"steps":[{
            "item_key":"target","status":"blocked","summary":"受控诊断：旧规则应复核，不冒充业务通过","checks":[]}]}),
            response_summary={"mode":"ok","finish_reason":"stop"})


@pytest.mark.asyncio
@LIVE
@pytest.mark.parametrize("configure_admission",[False,True],ids=["original-harness","production-domain-service"])
async def test_actual_invalid_after_start_before_approval_does_not_send_pending_action(tmp_path,retention_http,monkeypatch,configure_admission):
    # Keep independent original evidence for both real-store arrangements.
    scope="production-domain-service" if configure_admission else "original-harness"
    for key in ("QA_REQUIREMENT_EVIDENCE_DIR","QA_ENVIRONMENT_EVIDENCE_DIR"):
        if os.getenv(key):
            monkeypatch.setenv(key,str(Path(os.environ[key])/scope))
    async with decisions_environment(tmp_path,retention_http) as f:
        binding = PostgresBusinessPlanning(applicability=f.decision_store)
        f.env.service._environments = f.runs._environments = binding
        original = f.values[4]
        f.env.service._models = SequenceModel(lambda context:finish(item(context,original.case.case_key,key="target")))
        plan = await f.env.service.create(f.project.id,CasePlanningRequest(objective="复核旧保留期的待执行操作",
            environment=selection(f,1),candidate_case_ids=[original.case.id]))
        assert plan.status == "planned"
        assert plan.config_snapshot.policy.action_binding_protocol is None
        assert plan.config_snapshot.policy.action_admission_protocol is None
        original_plan=plan.model_dump(mode="json")
        creator = CasePlanRunService(run_store=f.runs,suite_store=f.suites,plan_store=f.env.store,
            case_service=f.env.cases,project_service=f.env.projects)
        detail = await creator.create(f.project.id,plan.id,CasePlanRunRequest(creation_key="pending-action-research",mode_key="api_testing"))
        agent = PendingRuleAgent()
        async with agent_runtime(f,agent,action_admission=configure_admission) as (runs,adapter,reader,clock):
            assert (f.jobs._case_action_admission is not None) is configure_admission
            entry,attempt = (await f.runs.claim_items(run_id=detail.run.id,worker_id="action-research",limit=1,
                lease_seconds=120,now=clock[0]))[0]
            await runs.start_item(entry.id,RunItemLeaseRequest(lease_token=attempt.lease_token))
            async def args():
                return {"run":await runs.get_record(detail.run.id),"item":await runs.get_item(entry.id),
                    "case":await f.env.cases.get_case(entry.case_id),"version":await f.env.cases.get_version(entry.case_version_id),
                    "attempt_id":(await runs.get_latest_attempt(entry.id)).id}
            before = [len(calls) for calls in f.actual_target_calls]
            waiting = await adapter.execute(**await args())
            assert isinstance(waiting,AgentCaseApprovalWait)
            approval = next(a for a in await reader.list_approvals(waiting.session_id) if a.id == waiting.approval_id)
            await runs.mark_waiting_approval(entry.id,RunItemApprovalWaitRequest(lease_token=attempt.lease_token,
                approval_id=approval.id,tool_job_id=waiting.tool_job_id,reason=waiting.summary,
                approval_scope_hash=approval.metadata["approval_scope_hash"]))
            pending = await f.jobs.get_job(waiting.tool_job_id)
            assert pending.status.value == "waiting_approval" and [len(calls) for calls in f.actual_target_calls] == before
            assert "case_action_binding" not in pending.metadata
            assert "case_action_admission" not in pending.metadata
            invalid = await f.decision_client.post(f.decision_routes[1],json=decision_request(f,1,
                key="invalid-while-pending",status="effective",case_status="invalid"))
            assert invalid.status_code == 201,invalid.text
            save_decision_evidence(f,"action-before-approval",run=(await runs.get(detail.run.id)).model_dump(mode="json"),
                fixed_plan=plan.model_dump(mode="json"),current_review=invalid.json(),pending_job=pending.model_dump(mode="json"),
                approval=approval.model_dump(mode="json"),actual_HTTP_before=before,
                model_requests=[r.model_dump(mode="json") for r in agent.requests],actual_business_HTTP_sent=False)
            resumed = await runs.resume_waiting_approval(entry.id,approval.id)
            await runs.start_item(entry.id,RunItemLeaseRequest(lease_token=resumed.lease_token))
            if not configure_admission:
                # The old Harness deliberately lacks the domain collaborator
                # supplied by production. It must preserve the pending action
                # as unconfirmed, without converting that absence to execution.
                with pytest.raises(CaseActionClaimUnavailable):
                    await adapter.resume_approval(**await args(),approval_id=approval.id,
                        payload=ApprovalDecisionRequest(decision=ToolApprovalStatus.approved))
                job = await f.jobs.get_job(waiting.tool_job_id)
                after = [len(calls) for calls in f.actual_target_calls]
                assert after == before
                assert job.status.value == "waiting_approval" and job.started_at is None
                assert "case_action_binding" not in job.metadata and "case_action_admission" not in job.metadata
                assert plan.model_dump(mode="json")==original_plan
                save_decision_evidence(f,"action-unconfirmed-without-domain-service",fixed_plan=original_plan,
                    current_review=invalid.json(),actual_job=job.model_dump(mode="json"),
                    actual_HTTP_before=before,actual_HTTP_after=after,domain_service_configured=False,
                    result_not_completed=True)
                return
            outcome = await adapter.resume_approval(**await args(),approval_id=approval.id,
                payload=ApprovalDecisionRequest(decision=ToolApprovalStatus.approved))
            context = build_agent_case_context(await runs.get(detail.run.id),await runs.get_item(entry.id),
                await f.env.cases.get_version(entry.case_version_id))
            result = await runs.complete_item(entry.id,outcome.completion)
            saved = await runs.get(detail.run.id)
            job = await f.jobs.get_job(waiting.tool_job_id)
            after = [len(calls) for calls in f.actual_target_calls]
            save_decision_evidence(f,"action-after-approval",run=saved.model_dump(mode="json"),fixed_plan=plan.model_dump(mode="json"),
                current_review=invalid.json(),pending_job=pending.model_dump(mode="json"),actual_job=job.model_dump(mode="json"),
                actual_result=result.model_dump(mode="json"),original_agent_context=context.execution_json(),
                model_requests=[r.model_dump(mode="json") for r in agent.requests],actual_HTTP_before=before,actual_HTTP_after=after,
                new_pending_action_HTTP=after[1]-before[1],controlled_model=True,autonomous_external_model_verified=False,
                sole_case_without_preparation_or_cleanup=True,production_domain_service_configured=configure_admission)
            assert plan.model_dump(mode="json")==original_plan
            assert "case_action_binding" not in job.metadata and "case_action_admission" not in job.metadata
            assert job.status.value=="denied" and job.started_at is None
            assert job.metadata["case_environment_check"]["reviews"]==[invalid.json()]
            assert job.metadata["case_environment_check"]["phase"]=="action_claim"
            assert after == before,"explicit invalid after start still executed a pending approved action"
