"""Real old-plan actions share current environment checks and the original CAS."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
from threading import Event
from uuid import uuid4

import pytest

from src.application.runtime.case_action_binding import CaseActionClaimUnavailable, case_claim_required
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.application.test_runs.plan_run_service import CasePlanRunService
from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
from src.infrastructure.postgres_runtime import postgres_connect
from src.core.log_format import ContextFormatter
from src.registry.tools import ToolRegistry
from src.runtime.postgres_business_environment_store import environment_digest
from src.runtime.postgres_business_planning import PostgresBusinessPlanning
from src.schemas.case_planning import CasePlanningRequest, CasePlanRunRequest
from src.schemas.run_management import RunItemLeaseRequest
from src.schemas.tool_runtime import ModelToolCall
from test_agent_case_session import ControlledAgent
from test_business_applicability import decisions_environment, decision_request, save_decision_evidence
from test_business_environment_admission import agent_runtime
from test_business_planning import selection
from test_case_planning import SequenceModel, finish, item
from test_requirement_execution import retention_http
from test_requirement_reviews import LIVE


@asynccontextmanager
async def legacy_actions(tmp_path, target):
    async with decisions_environment(tmp_path,target) as f:
        f.env.service._environments = f.runs._environments = PostgresBusinessPlanning(applicability=f.decision_store)
        original = f.values[4]
        f.env.service._models = SequenceModel(lambda context: finish(item(context,original.case.case_key,key="target")))
        plan = await f.env.service.create(f.project.id,CasePlanningRequest(objective="核对原待审批动作",
            environment=selection(f,1),candidate_case_ids=[original.case.id]))
        assert plan.status=="planned" and plan.config_snapshot.policy.action_admission_protocol is None
        creator = CasePlanRunService(run_store=f.runs,suite_store=f.suites,plan_store=f.env.store,
            case_service=f.env.cases,project_service=f.env.projects)
        detail = await creator.create(f.project.id,plan.id,CasePlanRunRequest(creation_key="legacy-claim",mode_key="api_testing"))
        async with agent_runtime(f,ControlledAgent(),action_admission=True) as (runs,adapter,reader,clock):
            entry,attempt = (await f.runs.claim_items(run_id=detail.run.id,worker_id="legacy-claim",limit=1,
                lease_seconds=120,now=clock[0]))[0]
            await runs.start_item(entry.id,RunItemLeaseRequest(lease_token=attempt.lease_token))
            entry=await runs.get_item(entry.id)
            context,checkpoint,attempt=await adapter._load(run=await runs.get_record(detail.run.id),
                item=entry,attempt_id=attempt.id,version=await f.env.cases.get_version(entry.case_version_id))
            await adapter._save(entry,attempt,checkpoint.model_copy(update={"phase":"running"}))
            execution=ToolExecutionContext(session_id=checkpoint.session_id,turn_id=checkpoint.turn_id,trace_id="legacy-claim",
                user_message=context.objective,normalized_input=context.objective,
                context_bundle={**context.runtime_context(),"case_execution_managed":True,"attempt_id":attempt.id})
            request=ModelToolCall(id="original-legacy-call",name="api-test-runner",arguments={"worker_action":"execute_task",
                "task":{"task_id":"original-legacy-call","method":"GET",
                    "path":context.business_environment.snapshot.configuration.payload.base_url+"/rule"}})
            tool=ToolRegistry().get(request.name)
            job=await f.jobs.create_job(tool=tool,call_id=request.id,session_id=execution.session_id,turn_id=execution.turn_id,
                trace_id=execution.trace_id,input_payload=request.arguments,metadata=execution.job_metadata(),once_per_call=True)
            execution=replace(execution,tool_job_id=job.id)
            original_attempt=await runs.get_latest_attempt(entry.id)
            original_plan=plan.model_dump(mode="json")
            p=SimpleNamespace(f=f,plan=plan,context=context,entry=entry,attempt=attempt,execution=execution,
                runtime=ToolRuntimeService(tool_job_service=f.jobs),request=request,tool=tool,job=job,runs=runs)
            try:
                yield p
            finally:
                assert plan.model_dump(mode="json")==original_plan
                assert await runs.get_latest_attempt(entry.id)==original_attempt


async def review(p, **changes):
    reply=await p.f.decision_client.post(p.f.decision_routes[1],json=decision_request(p.f,1,
        key="legacy-current-review-"+uuid4().hex,status=changes.get("status","effective"),
        case_status=changes.get("case_status","invalid"),previous=changes.get("previous")))
    assert reply.status_code==201,reply.text
    return reply.json()


def calls(p):
    return [len(values) for values in p.f.actual_target_calls]


def assert_legacy(job):
    assert "case_action_binding" not in job.metadata and "case_action_admission" not in job.metadata
    receipt=job.metadata["case_environment_check"]
    assert receipt["phase"]=="action_claim"
    assert receipt["sha256"]==environment_digest({k:v for k,v in receipt.items() if k!="sha256"})
    return receipt


@pytest.mark.asyncio
@LIVE
async def test_legacy_unknown_review_allows_one_send_and_terminal_replay_preserves_receipt(tmp_path,retention_http):
    async with legacy_actions(tmp_path,retention_http) as p:
        current=await review(p,status="unknown",case_status="unknown")
        before=calls(p)
        result=await p.runtime.execute(p.tool,p.request,p.execution)
        job=await p.f.jobs.get_job(p.job.id)
        assert result.status==job.status.value=="completed" and calls(p)==[before[0],before[1]+1]
        assert assert_legacy(job)["current_reviews"]==[current]
        manifest=await AgentCaseAssessmentService(p.f.jobs).evidence_manifest(context=p.context,tool_records=[result],
            session_id=p.execution.session_id,turn_id=p.execution.turn_id,attempt_id=p.attempt.id)
        assert manifest[0]["case_environment_check"]==job.metadata["case_environment_check"]
        assert "case_action_admission" not in manifest[0] and "case_action_binding" not in manifest[0]
        await review(p,previous=current["id"])
        assert (await p.runtime.execute(p.tool,p.request,p.execution)).status=="completed"
        assert await p.f.jobs.get_job(p.job.id)==job and calls(p)==[before[0],before[1]+1]


@pytest.mark.asyncio
@LIVE
@pytest.mark.parametrize("boundary",["claim_reply","handler_reply","output_delivery"])
async def test_legacy_unknown_and_observed_return_are_never_resent(tmp_path,retention_http,monkeypatch,boundary):
    async with legacy_actions(tmp_path,retention_http) as p:
        before=calls(p)
        admission=p.f.jobs._case_action_admission
        with monkeypatch.context() as patch:
            if boundary=="claim_reply":
                original=admission._claim
                def lost(*args):
                    original(*args)
                    raise ConnectionError("actual old-plan claim reply lost")
                patch.setattr(admission,"_claim",lost)
            elif boundary=="handler_reply":
                original=p.runtime._handlers[p.tool.key]
                async def lost(*args):
                    await original(*args)
                    raise ConnectionError("actual old-plan HTTP return lost")
                patch.setitem(p.runtime._handlers,p.tool.key,lost)
            else:
                async def interrupted(*args,**kwargs):
                    raise ConnectionError("actual old-plan output processing interrupted")
                patch.setattr(p.f.jobs,"finish_output_processing",interrupted)
                patch.setattr(p.f.jobs,"recover_observed_output",interrupted)
            with pytest.raises(CaseActionClaimUnavailable if boundary!="output_delivery" else ConnectionError):
                await p.runtime.execute(p.tool,p.request,p.execution)
        observed=await p.f.jobs.get_job(p.job.id)
        assert observed.status.value=="running" and observed.started_at is not None
        assert_legacy(observed)
        after_first=calls(p)
        assert after_first==[before[0],before[1]+(boundary!="claim_reply")]
        await review(p)
        if boundary=="output_delivery":
            repeated=await p.runtime.execute(p.tool,p.request,p.execution)
            recovered=await p.f.jobs.get_job(p.job.id)
            assert repeated.status==recovered.status.value=="partial"
            assert recovered.metadata["case_environment_check"]==observed.metadata["case_environment_check"]
            assert recovered.output_payload["task_result"]==observed.output_payload["task_result"]
        else:
            with pytest.raises(CaseActionClaimUnavailable):
                await p.runtime.execute(p.tool,p.request,p.execution)
            assert await p.f.jobs.get_job(p.job.id)==observed
        assert calls(p)==after_first


@pytest.mark.asyncio
@LIVE
async def test_legacy_context_mismatch_or_expired_lease_does_not_claim_or_send(tmp_path,retention_http):
    async with legacy_actions(tmp_path,retention_http) as p:
        before=calls(p)
        for field,value in [("objective","changed"),("target_key","foreign-target")]:
            bundle=deepcopy(p.execution.context_bundle)
            bundle["case_execution"][field]=value
            with pytest.raises(CaseActionClaimUnavailable):
                await p.runtime.execute(p.tool,p.request,replace(p.execution,context_bundle=bundle))
            assert await p.f.jobs.get_job(p.job.id)==p.job and calls(p)==before
        with postgres_connect(p.f.env.settings) as conn,conn.cursor() as cur:
            cur.execute("SELECT clock_timestamp()-INTERVAL '1 second' AS expired")
            p.f.runs._write_item(cur,p.entry.model_copy(update={"lease_expires_at":cur.fetchone()["expired"]}))
        with pytest.raises(CaseActionClaimUnavailable):
            await p.runtime.execute(p.tool,p.request,p.execution)
        assert await p.f.jobs.get_job(p.job.id)==p.job and calls(p)==before


@pytest.mark.asyncio
@LIVE
async def test_legacy_confirming_transaction_precedes_claim_and_no_after_phase_is_invented(tmp_path,retention_http,monkeypatch):
    async with legacy_actions(tmp_path,retention_http) as p:
        locked,release=asyncio.Event(),Event()
        loop=asyncio.get_running_loop()
        env=p.f.decision_store._environments
        original=env._project
        def hold(cur,project_id):
            result=original(cur,project_id)
            if not locked.is_set():
                loop.call_soon_threadsafe(locked.set)
                if not release.wait(10):
                    raise TimeoutError("owned review lock was not released")
            return result
        before=calls(p)
        # An old unbound business payload may contain this field. It is not
        # evidence of an after phase and must not grant its exemption.
        request=p.request.model_copy(deep=True)
        request.arguments["_case_action"]={"item_key":"after_read","phase":"after"}
        job=await p.f.jobs.create_job(tool=p.tool,call_id="unbound-after",session_id=p.execution.session_id,
            turn_id=p.execution.turn_id,trace_id=p.execution.trace_id,input_payload=request.arguments,
            metadata=p.execution.job_metadata(),once_per_call=True)
        execution=replace(p.execution,tool_job_id=job.id)
        with monkeypatch.context() as patch:
            patch.setattr(env,"_project",hold)
            updating=asyncio.create_task(review(p))
            claiming=None
            try:
                await asyncio.wait_for(locked.wait(),5)
                claiming=asyncio.create_task(p.runtime.execute(p.tool,request,execution))
                blocked=[]
                for _ in range(50):
                    with postgres_connect(p.f.env.settings) as conn,conn.cursor() as cur:
                        cur.execute("SELECT pid FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE %s",
                            ("%"+p.f.env.settings.database.postgres_project_table+"%",))
                        blocked=list(cur.fetchall())
                    if blocked:
                        break
                    await asyncio.sleep(.02)
                assert blocked and not claiming.done() and calls(p)==before
            finally:
                release.set()
                current=await updating
                result=await claiming if claiming else None
        saved=await p.f.jobs.get_job(job.id)
        assert result.status==saved.status.value=="denied" and saved.started_at is None
        receipt=assert_legacy(saved)
        assert receipt["reviews"]==receipt["current_reviews"]==[current] and calls(p)==before
        save_decision_evidence(p.f,"legacy-confirmation-lock",actual_job=saved.model_dump(mode="json"),
            actual_HTTP_before=before,actual_HTTP_after=calls(p),actual_PG_wait=True,
            no_invented_action_binding=True,no_inferred_cleanup_phase=True)


def test_claim_selection_preserves_unmanaged_and_no_environment_contract():
    assert not case_claim_required({"case_execution_managed":True,"case_execution":{}})
    assert not case_claim_required({"case_execution":{"business_environment":{}}})
    assert case_claim_required({"case_execution_managed":True,"case_execution":{"business_environment":{}}})
    assert case_claim_required({"case_execution":{"action_admission_protocol":"case-action-admission-v1"}})


async def claim_after_lock_expiry(*, settings, runs, entry, lock_sql, lock_parameters, waiting_query,
        execute, unchanged, expire=None):
    with postgres_connect(settings) as conn,conn.cursor() as cur:
        cur.execute("SELECT clock_timestamp()+INTERVAL '3 seconds' AS deadline")
        expiry=cur.fetchone()["deadline"]
        if expire is None:
            runs._write_item(cur,entry.model_copy(update={"lease_expires_at":expiry}))
        else:
            expire(cur,expiry)
    # The real claim must actually wait on this owned row until the DB clock
    # proves expiry. Neither the claim implementation nor its clock is mocked.
    with postgres_connect(settings) as blocking,blocking.cursor() as lock:
        lock.execute(lock_sql,lock_parameters)
        lock.execute("SELECT pg_backend_pid() AS pid")
        blocking_pid=lock.fetchone()["pid"]
        claiming=asyncio.create_task(execute())
        try:
            blocked=False
            for _ in range(100):
                with postgres_connect(settings) as probe,probe.cursor() as cur:
                    cur.execute("SELECT EXISTS(SELECT 1 FROM pg_stat_activity WHERE wait_event_type='Lock' "
                        "AND query LIKE %s AND %s=ANY(pg_blocking_pids(pid))) AS blocked",
                        (waiting_query,blocking_pid))
                    blocked=cur.fetchone()["blocked"]
                if blocked:
                    break
                assert not claiming.done(),"Claim did not wait for the original Job"
                await asyncio.sleep(.02)
            assert blocked and not claiming.done() and unchanged()
            for _ in range(150):
                with postgres_connect(settings) as probe,probe.cursor() as cur:
                    cur.execute("SELECT clock_timestamp()>=%s AS expired",(expiry,))
                    expired=cur.fetchone()["expired"]
                if expired:
                    break
                await asyncio.sleep(.025)
            assert expired and not claiming.done()
        finally:
            blocking.rollback()
            outcome=await asyncio.gather(claiming,return_exceptions=True)
    return outcome[0],expiry


@pytest.mark.asyncio
@LIVE
@pytest.mark.parametrize("invalid",[False,True])
async def test_legacy_claim_waiting_for_original_job_lock_rechecks_live_item_lease(tmp_path,retention_http,invalid,caplog):
    async with legacy_actions(tmp_path,retention_http) as p:
        if invalid:
            await review(p)
        before=calls(p)
        table=p.f.env.settings.database.postgres_tool_job_table
        outcome,expiry=await claim_after_lock_expiry(settings=p.f.env.settings,runs=p.f.runs,entry=p.entry,
            lock_sql=f"SELECT id FROM {table} WHERE id=%s FOR UPDATE",lock_parameters=(p.job.id,),
            waiting_query=f"%{table}%FOR UPDATE%",execute=lambda:p.runtime.execute(p.tool,p.request,p.execution),
            unchanged=lambda:calls(p)==before)
        saved=await p.f.jobs.get_job(p.job.id)
        save_decision_evidence(p.f,"legacy-job-lock-expiry-"+str(invalid),invalid=invalid,
            actual_job=saved.model_dump(mode="json"),original_job=p.job.model_dump(mode="json"),
            actual_HTTP_before=before,actual_HTTP_after=calls(p),actual_PG_wait=True,
            lease_expiry=expiry.isoformat(),outcome_type=type(outcome).__name__)
        assert isinstance(outcome,CaseActionClaimUnavailable)
        assert saved==p.job and calls(p)==before
        rejected=[r for r in caplog.records if r.message=="case_action_live_lease_rejected"]
        assert len(rejected)==1
        diagnostics=json.loads(ContextFormatter("%(message)s").format(rejected[0]).split(" diagnostics=",1)[1])
        assert diagnostics["case_lease_expires_at"]==expiry.isoformat()
        assert diagnostics["case_item_status"]=="running" and diagnostics["automatic_replay"] is False
