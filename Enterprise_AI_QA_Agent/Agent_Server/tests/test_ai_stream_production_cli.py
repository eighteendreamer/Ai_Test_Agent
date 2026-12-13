"""Production main and original CLIs execute a reviewed SDK case on loopback.

No AppContainer/Runner/queue or repository is replaced. Local model replies
are controlled. Real supplier/SLA, backup and independent dependency install
remain outside this acceptance scope.
"""
from copy import deepcopy
from html import unescape
import hashlib
import json
import os
import re
from uuid import uuid4

import httpx
from langchain_core.messages import messages_to_dict
from playwright.async_api import expect
from pydantic import SecretStr
import pytest
from redis.asyncio import Redis

from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.deep_agents.native_terminal import read_native_terminal_original
from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadStage
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.storage_utils import make_json_safe
from src.registry.models import ModelRegistry
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.controlled_case_admission import ControlledCaseApprovalSettlementCheckpoint
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.model_config import ModelCapabilitiesOverride, ModelInvocationRequest
from src.schemas.settings import ModelConfigUpdateRequest
from src.core.config import DeepAgentsConfig, FrameworkMessageSubmissionPolicy
from tests.test_ai_stream_main_composition_live import committed_sdk_release
from tests.test_case_planning import item, finish
from tests.test_document_full_product import product_browser
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, free_port, isolated_runtime, wait_api
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider, _reply, _tool_reply


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_AI_STREAM_PRODUCTION_CLI") != "1",
    reason="explicit real main/CLIs, isolated storage and loopback SDK target")
KEY = "performance-test-runner"


def text_blocks(value):
    if isinstance(value,str):
        return [value]
    if isinstance(value,list):
        return [text for block in value for text in text_blocks(block)]
    if isinstance(value,dict) and isinstance(value.get("text"),str):
        return [value["text"]]
    return []


def native_request_parts(transport,body):
    """Read the fixture's actual native wire; never look up database values."""
    if transport=="openai_chat_completions":
        messages=body["messages"]
        systems=[text for m in messages if m["role"] in {"system","developer"} for text in text_blocks(m["content"])]
        users=[text for m in messages if m["role"]=="user" for text in text_blocks(m["content"])]
        outputs=[m["content"] for m in messages if m["role"]=="tool"]
    elif transport=="openai_responses":
        messages=body["input"]
        systems=text_blocks(body["instructions"]) if "instructions" in body else [
            text for m in messages if m.get("role") in {"system","developer"} for text in text_blocks(m["content"])]
        users=[text for m in messages if m.get("role")=="user" for text in text_blocks(m["content"])]
        outputs=[m["output"] for m in messages if m.get("type")=="function_call_output"]
    elif transport=="anthropic_messages":
        systems=text_blocks(body["system"])
        users=[text for m in body["messages"] if m["role"]=="user" for text in text_blocks(m["content"])]
        outputs=[block["content"] for m in body["messages"]
            if isinstance(m["content"],list) for block in m["content"] if block.get("type")=="tool_result"]
    else:
        assert transport=="google_gemini_generate_content"
        systems=text_blocks(body["systemInstruction"]["parts"])
        users=[text for m in body["contents"] if m["role"]=="user" for text in text_blocks(m["parts"])]
        outputs=[part["functionResponse"]["response"] for m in body["contents"] for part in m["parts"] if "functionResponse" in part]
    return systems,users,outputs


def native_text_reply(transport,text):
    response=_reply(transport)
    if transport=="openai_chat_completions":
        response["choices"][0]["message"]["content"]=text
    elif transport=="openai_responses":
        response["output"][0]["content"][0]["text"]=text
    elif transport=="anthropic_messages":
        response["content"][0]["text"]=text
    else:
        response["candidates"][0]["content"]["parts"][0]["text"]=text
    return response


def native_tool_reply(transport,arguments):
    response=_tool_reply(transport)
    if transport=="openai_chat_completions":
        response["choices"][0]["message"]["tool_calls"][0]["function"]={"name":KEY,"arguments":json.dumps(arguments)}
    elif transport=="openai_responses":
        response["id"]="resp_main_sdk_tool"
        response["output"][0].update(name=KEY,arguments=json.dumps(arguments))
    elif transport=="anthropic_messages":
        response["content"]=[{"type":"tool_use","id":"native-call","name":KEY,"input":arguments}]
    else:
        response["candidates"][0]["content"]["parts"][0]["functionCall"].update(name=KEY,args=arguments)
    return response


def production_replies(transport, decision, phases, *, sla_receipt_mode="literal", serial_texts=()):
    def respond(body):
        systems,users,previous=native_request_parts(transport,body)
        response=_reply(transport)
        if systems == ["Return the reviewed workload fixture."]:
            phase="sdk_load"
            index=phases.count(phase)
            if index < len(serial_texts):
                response=native_text_reply(transport,serial_texts[index])
        elif "Complete Frozen Case and Preparation Data" in "\n".join(systems):
            system="\n".join(systems)
            match=re.search(r'<untrusted_content[^>]*>\s*(\{.*?\})\s*</untrusted_content>',
                system[system.index("Complete Frozen Case and Preparation Data"):],re.S)
            assert match is not None
            frozen=json.loads(unescape(match.group(1)))
            step,=frozen["steps"]
            assert step["item"]["key"] == "target"
            if not previous:
                plan=AIStreamLoadPlan.model_validate(step["content_json"]["ai_stream_load_plan"])
                arguments={"ai_stream_load_ref":{"schema_version":1,"workload_id":str(plan.workload_id),
                    "plan_sha256":plan.fingerprint},"_case_action":{"item_key":"target"}}
                response=native_tool_reply(transport,arguments)
                phase="graph_tool"
            else:
                assert len(previous)==1
                checks=[]
                if decision=="approved":
                    returned=previous[0] if transport=="google_gemini_generate_content" else json.loads("".join(text_blocks(previous[0])))
                    checks=[{"name":"completed reviewed finite samples","expected_path_tokens":["expected_completed_samples"],
                        "operator":"equals","observations":[{"call_id":returned["output_reference"]["call_id"],
                            "output_path_tokens":["metrics","ai_stream","sample_count"]}]}]
                    if "expected_ai_sla_passed" in step["content_json"] and sla_receipt_mode != "omitted":
                        checks.append({"name":"reviewed AI SLA","expected_path_tokens":["expected_ai_sla_passed"],
                            "operator":"equals","observations":[{"call_id":returned["output_reference"]["call_id"],
                                "output_path_tokens":["sla_result","passed"]}]})
                        if sla_receipt_mode == "semantic_pass":
                            checks[-1].update(operator="semantic",verdict="passed",reason="Controlled incorrect model claim.")
                response=native_text_reply(transport,json.dumps({"schema_version":1,"steps":[{"item_key":"target",
                    "status":"passed" if decision=="approved" else "blocked",
                    "summary":"Reviewed finite sample evidence.",
                    "checks":checks,"outputs":{}}]}))
                phase="graph_receipt"
        else:
            # Same planner input/output DTO as the original production CLI
            # fixture; never read an internal database identity in the provider.
            user,=users
            context=json.loads(user)
            response=native_text_reply(transport,json.dumps(finish(item(context,"sdk-main-case",key="target"))))
            phase="planning"
        phases.append(phase)
        return response
    return respond


def returned_owner_diagnostics(directory, task_ids, binding_id):
    """Observe the original child logs; a closed heartbeat grants no ACK."""
    observations=[]
    for index,task_id in enumerate(task_ids):
        lines=(directory/f"sdk-v2-{index}.stderr").read_text(encoding="utf-8").splitlines()
        for event in ("controlled_case_execution_owner_rejected","framework_runtime_owner_rejected"):
            assert not any(": "+event+" diagnostics=" in line for line in lines),event
        closed=[json.loads(line.split(" diagnostics=",1)[1]) for line in lines
            if ": framework_execution_renewal_closed diagnostics=" in line]
        for diagnostic in closed:
            assert diagnostic["task_id"]==task_id and diagnostic["binding_id"]==binding_id
            assert diagnostic["task_status"]=="completed" and diagnostic["automatic_replay"] is False
        # Completion can cancel the monitor before its next heartbeat. The
        # original PG/receipt assertions prove the commit even with zero here.
        observations.append({"task_id":task_id,"closed_heartbeats":len(closed),"owner_rejections":0})
    return observations


@pytest.mark.asyncio
@pytest.mark.parametrize("transport",TRANSPORTS)
@pytest.mark.parametrize("decision",["approved","denied"])
async def test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action(tmp_path,committed_sdk_release,decision,transport,
        frozen_sla=None,expected_formal_status=None,sla_receipt_mode="literal",stage_duration_seconds=None,metrics_probe=None,
        runtime_factory=isolated_runtime,before_worker=None,approval_wait_probe=None,submission_deadline_seconds=300,
        serial_texts=()):
    release_store,_,reference=committed_sdk_release
    phases=[]
    replies=production_replies(transport,decision,phases,sla_receipt_mode=sla_receipt_mode,serial_texts=serial_texts)
    serial_count=len(serial_texts) or 1
    expected_samples=serial_count+2
    with _provider(transport,response_factory=replies) as (provider,sends):
        async with runtime_factory(tmp_path) as (settings,processes,run_queue,objects,owned):
            configure_live_rustfs(settings)
            credential=uuid4().hex
            settings.api_auth_token=SecretStr(credential)
            reference_path=tmp_path/"main-release.json"
            reference_path.write_text(reference.model_dump_json(),encoding="utf-8")
            settings.deep_agents=DeepAgentsConfig(**{**settings.deep_agents.model_dump(),"enabled":True,
                "checkpoint_enabled":True,"governed_tools_enabled":True,"controlled_case_execution_enabled":True,
                "ai_stream_load_enabled":True,"ai_stream_history_enabled":True,"new_turns_enabled":True,
                "pilot_mode_keys":["performance_testing"],"release_store":release_store,"release_reference":reference_path,
                "message_submission_policy":None,"controlled_case_submission_policy":FrameworkMessageSubmissionPolicy(
                    # Match the existing full production CLI fixture. Root
                    # policy reserves UTF-8 bytes, not the provider token count;
                    # the complete schemas plus original report exceed 100k.
                    checkpoint_namespace="main-sdk-cli:v2",max_calls=8,max_tokens=1_000_000,
                    deadline_seconds=submission_deadline_seconds)})
            stream=settings.orchestration.agent_task_stream+":sdk-main-v2"
            settings.orchestration.agent_task_v2_stream=stream
            settings.orchestration.agent_task_v2_consumer_group=stream+":workers"
            models=MySQLModelConfigStore(settings); models.initialize()
            model=models.upsert(ModelConfigUpdateRequest(model_name="controlled-sdk-main",provider=_config(transport,provider).provider,
                transport=transport,base_url=provider,api_key=uuid4().hex,is_active=True,
                use_provider_defaults=False,capability_overrides=ModelCapabilitiesOverride(streaming=True),max_output_tokens=512))
            runtime=ModelRuntimeService(ModelRegistry(store=models),settings)
            workload=AIStreamLoadPlan.freeze(model_runtime=runtime,model_key=model.key,
                request=ModelInvocationRequest(system_prompt="Return the reviewed workload fixture.",
                    messages=[{"role":"user","content":"reviewed input"}]),
                stages=(AIStreamLoadStage(concurrency=1,requests=serial_count),
                    AIStreamLoadStage(concurrency=2,requests=2,duration_seconds=stage_duration_seconds)),sla=frozen_sla)
            processes.env=child_environment(settings)
            port=free_port()
            api_args=("-m","uvicorn","src.main:app","--host","127.0.0.1","--port",str(port))
            api=processes.start("sdk-main-api",*api_args)
            queue=RedisTaskQueue(settings.database.redis_url,stream=stream,group=settings.orchestration.agent_task_v2_consumer_group)
            await queue.connect()
            redis=Redis.from_url(settings.database.redis_url)
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1",headers={"Authorization":"Bearer "+credential},timeout=60) as client:
                    await wait_api(client,api)
                    async def post(path,payload,status=200):
                        response=await client.post(path,json=payload)
                        assert response.status_code==status,(response.status_code,response.text,phases)
                        return response.json()
                    async def get(path):
                        response=await client.get(path); assert response.status_code==200,(response.status_code,response.text)
                        return response.json()
                    project=await post("/projects",{"project_key":"sdk-main-"+uuid4().hex,"name":"SDK production entry acceptance"},201)
                    response=await client.put(f"/projects/{project['id']}/case-plans/policy",json={"action_binding_protocol":"case-action-binding-v1"})
                    assert response.status_code==200,response.text
                    content={"objective":"Run only this reviewed SDK workload","ai_stream_load_plan":workload.model_dump(mode="json"),
                        "expected_completed_samples":expected_samples}
                    if frozen_sla is not None:
                        content["expected_ai_sla_passed"]=True
                    case=await post(f"/projects/{project['id']}/test-cases",{"case_key":"sdk-main-case","title":content["objective"],
                        "mode_key":"performance_testing","case_type":"json","content_json":content,
                        "source_refs":[{"source_type":"manual","source_id":"sdk-main-reviewed"}],"model_key":"manual",
                        "prompt_version":"manual-v1","skill_versions":{"manual":"v1"}},201)
                    case_id=case["case"]["id"]
                    await post(f"/test-cases/{case_id}/submit-review",{})
                    await post(f"/test-cases/{case_id}/activate",{})
                    parent=await post("/sessions",{"title":"SDK main parent","mode_key":"performance_testing",
                        "project_id":project["id"],"preferred_model":model.key,"selected_agent":"performance-testing-agent"})
                    plan=await post(f"/projects/{project['id']}/case-plans",{"objective":content["objective"],"model_key":model.key,
                        "candidate_case_ids":[case_id]},201)
                    assert plan["status"]=="planned",plan
                    launched=await post(f"/projects/{project['id']}/case-plans/{plan['id']}/runs",{"creation_key":"sdk-main-"+uuid4().hex,
                        "mode_key":"performance_testing","session_id":parent["id"]},201)
                    run_id,item_id=launched["run"]["id"],launched["items"][0]["id"]
                    assert await PostgresTaskOutbox(settings).relay_once(run_queue,limit=1)==1
                    initial=processes.start("sdk-run-admission","-m","src.cli.run_redis_worker","--once","--worker-id","sdk-run-admission")
                    assert await processes.wait(initial,timeout=180)==0
                    with postgres_connect(settings) as conn,conn.cursor() as cur:
                        cur.execute(f"SELECT id,operation,status,runtime_binding,input_payload FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s",(item_id,))
                        task,=cur.fetchall()
                    assert task["operation"]=="case_execute" and task["status"]=="queued"
                    binding=task["runtime_binding"]
                    assert binding["release_reference"]==reference.model_dump(mode="json") and binding["runtime_kind"]=="langgraph"
                    assert phases==["planning"]
                    for step in range(2):
                        assert await PostgresTaskOutbox(settings).relay_once(queue,limit=10)==1
                        if before_worker is not None:
                            await before_worker(step,settings,processes,queue,sends,phases)
                        worker=processes.start(f"sdk-v2-{step}","-m","src.cli.run_agent_v2_worker","--once","--worker-id",f"sdk-v2-{step}",
                            "--release-store",str(release_store),"--release-reference",str(reference_path))
                        assert await processes.wait(worker,timeout=300)==0
                        detail=await get("/runs/"+run_id)
                        if step==0:
                            waiting,=detail["items"]
                            assert waiting["status"]=="waiting_approval",detail
                            assert phases==["planning","graph_tool"] and len(sends)==2
                            if approval_wait_probe is not None:
                                await approval_wait_probe(client,settings,processes,waiting)
                            accepted=await post(f"/run-items/{item_id}/approval",{"approval_id":waiting["approval_id"],"decision":decision},202)
                            assert accepted["task"]["operation"]=="case_approval"
                        else:
                            assert detail["run"]["status"]=="completed",detail
                    expected_status=expected_formal_status or ("passed" if decision=="approved" else "blocked")
                    assert detail["items"][0]["status"]==expected_status,detail
                    assert len(detail["results"])==1
                    attempt,=detail["attempts"]
                    assert attempt["checkpoint_version"]==13
                    checkpoint=ControlledCaseApprovalSettlementCheckpoint.model_validate(attempt["checkpoint_payload"])
                    asset=checkpoint.runtime_result_asset
                    proof=asset.runtime_result.state["model_response_summary"]["native_terminal"]
                    with postgres_connect(settings) as conn,conn.cursor() as cur:
                        cur.execute(f"SELECT worker_id FROM {settings.database.postgres_agent_task_table} WHERE id=%s",(asset.task_id,))
                        producer=cur.fetchone()
                        source=RuntimeCheckpointSource(binding=asset.binding,owner_epoch=asset.owner_epoch,
                            task_id=asset.task_id,attempt_id=asset.attempt_id,worker_id=producer["worker_id"])
                        native=read_native_terminal_original(cur,settings,source,proof,
                            task["input_payload"]["case_execution_input"]["graph_input"])
                    native_messages=messages_to_dict(native.values["messages"])
                    assert len(native_messages)==4
                    for state in (asset.runtime_result.state,asset.runtime_result.snapshot.graph_state):
                        assert messages_to_dict(deserialize_messages(state["framework_messages"]))==native_messages
                    assert phases.count("sdk_load")== (expected_samples if decision=="approved" else 0)
                    assert phases.count("graph_tool")==phases.count("graph_receipt")==1
                    if metrics_probe is not None:
                        await metrics_probe(client, "completed", sends, phases)
                    stable_sends=len(sends)
                    assert len(await run_queue.pending())==1
                    terminal=processes.start("sdk-run-terminal-ack","-m","src.cli.run_redis_worker","--once","--worker-id","sdk-run-terminal-ack")
                    assert await processes.wait(terminal,timeout=180)==0
                    assert not await run_queue.pending() and await get("/runs/"+run_id)==detail
                    with postgres_connect(settings) as conn,conn.cursor() as cur:
                        cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} WHERE stream=%s AND payload->>'task_id'=%s ORDER BY id LIMIT 1",
                            (stream,accepted["task"]["id"]))
                        delivery=cur.fetchone()["payload"]
                    await queue.enqueue(delivery)
                    duplicate=processes.start("sdk-v2-terminal-duplicate","-m","src.cli.run_agent_v2_worker","--once","--worker-id","sdk-v2-terminal-duplicate",
                        "--release-store",str(release_store),"--release-reference",str(reference_path))
                    assert await processes.wait(duplicate,timeout=180)==0
                    assert len(sends)==stable_sends and await get("/runs/"+run_id)==detail
                    with postgres_connect(settings) as conn,conn.cursor() as cur:
                        cur.execute(f"SELECT id,status,output_payload FROM {settings.database.postgres_tool_job_table} WHERE session_id=%s",(binding["session_id"],))
                        job,=cur.fetchall()
                        job=dict(job)
                        cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",(binding["binding_id"],))
                        ledger=[FrameworkModelCallRecord.model_validate(r["record"]) for r in cur.fetchall()]
                    assert job["status"]==(("partial" if expected_formal_status=="blocked" and stage_duration_seconds is not None
                        else "completed") if decision=="approved" else "denied")
                    assert len(ledger)==(expected_samples+2 if decision=="approved" else 2) and all(r.phase=="completed" for r in ledger)
                    if decision=="approved":
                        assert max(r.intent.reserved_input_tokens for r in ledger)>100_000
                        if frozen_sla is not None:
                            assert job["output_payload"]["run_intent"]=="regression"
                            assert job["output_payload"]["metrics"]["ai_stream_load"]["sla"]==workload.sla.model_dump(mode="json")
                            assert job["output_payload"]["sla_result"]["scope"]=="ai_stream_stages"
                            assert job["output_payload"]["sla_result"]["passed"] is (True if expected_status=="passed" else None if expected_status=="blocked" else False)
                            verification,=checkpoint.assessment.verification_results
                            server_check,=[check for check in verification.metadata["checks"] if check["method"]=="server_sla"]
                            assert server_check["sla_result"]==job["output_payload"]["sla_result"]
                            assert server_check["status"]=={"passed":"passed","failed":"failed","blocked":"not_run"}[expected_status]
                    for call in ledger:
                        for ref in [call.request,*[o.response for o in call.response_observations],
                                *[v for w in call.wire_observations for v in (w.request,w.response)]]:
                            assert ref is not None; owned.append(ref.storage_uri)
                            raw=(await objects.read_object_uri(ref.storage_uri))["content"]
                            assert len(raw)==ref.size_bytes and hashlib.sha256(raw).hexdigest()==ref.sha256
                    for row in job["output_payload"].get("artifacts",[]):
                        if str(row.get("path","")).startswith("rustfs://"):
                            owned.append(row["path"])
                            if row["type"]=="ai_stream_load_json":
                                measurement=(await objects.read_object_uri(row["path"]))["content"]
                                assert len(measurement)==row["size_bytes"] and hashlib.sha256(measurement).hexdigest()==row["sha256"]
                                (tmp_path/"sdk-main-load-original.json").write_bytes(measurement)
                    reports=await get("/reports?limit=100")
                    entry=next(r for r in reports["items"] if r["session"]["id"]==binding["session_id"])
                    if decision=="approved":
                        assert entry["ai_stream_history_action"]=={"session_id":binding["session_id"],"tool_job_id":job["id"],"source_kind":"ai_stream_sdk"}
                        assert entry["report_meta"]["metrics_persistence"]["status"]=="not_configured"
                        stable=deepcopy(job)
                        url=f"/reports/sessions/{binding['session_id']}/jobs/{job['id']}/ai-stream-history"
                        receipts=[await post(url,None) for _ in range(2)]
                        assert all(r["status"]=="saved" and not r["retryable"] for r in receipts)
                        assert await get("/reports?limit=100")==reports
                        with postgres_connect(settings) as conn,conn.cursor() as cur:
                            cur.execute(f"SELECT id,status,output_payload FROM {settings.database.postgres_tool_job_table} WHERE id=%s",(job["id"],))
                            assert dict(cur.fetchone())==stable
                            cur.execute(f"SELECT count(*) AS n FROM {settings.database.postgres_perf_runs_table} WHERE run_id=%s",(job["id"],))
                            assert cur.fetchone()["n"]==1
                        evidence=tmp_path/"product"; evidence.mkdir()
                        async with product_browser(tmp_path,port,evidence,api_auth_token=credential) as (page,errors,network):
                            await expect(page.locator('.left-nav a[href="/reports"]')).to_be_visible()
                            await page.locator('.left-nav a[href="/reports"]').click()
                            await page.locator('.batch-item').filter(has_text=binding["session_id"][:8]).click()
                            await page.get_by_role("button",name="保存到性能历史",exact=True).click()
                            await expect(page.get_by_role("status")).to_contain_text("本次已确认保存到性能历史")
                            assert not errors and not [r for r in network if r["status"]>=400],(errors,network)
                    else:
                        assert entry["ai_stream_history_action"] is None
                    assert not await queue.pending() and await redis.xlen(stream+":dead_letter")==0
                    if metrics_probe is not None:
                        await metrics_probe(client, "replayed", sends, phases)
                    heartbeats=returned_owner_diagnostics(tmp_path,[task["id"],accepted["task"]["id"]],binding["binding_id"])
                    (tmp_path/"sdk-main-result.json").write_text(json.dumps(make_json_safe({"decision":decision,"transport":transport,"binding":binding,
                        "run":detail,"job":job,"ledger":[r.model_dump(mode="json") for r in ledger],"phases":phases,
                        "native_messages":native_messages,"native_proof":native.proof.model_dump(mode="json"),
                        "native_checkpoint_timestamp":native.checkpoint_timestamp,
                        "returned_owner_heartbeats":heartbeats,
                        "settlement_checkpoint":checkpoint.model_dump(mode="json"),
                        "report_entry":entry,"release":reference.model_dump(mode="json"),"provider_requests":len(sends)}),indent=2),encoding="utf-8")
            finally:
                await processes.stop(api)
                # Preserve real failures too. The original fixture drops its
                # own database next; collect only that DB's upload candidates.
                final={}
                with postgres_connect(settings) as conn,conn.cursor() as cur:
                    for name in (settings.database.postgres_agent_task_table+"_model_call",
                            settings.database.postgres_agent_task_table+"_model_budget",
                            settings.database.postgres_agent_task_table+"_model_upload",
                            settings.database.postgres_tool_artifact_table):
                        cur.execute("SELECT to_regclass(%s) AS existing",(name,))
                        if cur.fetchone()["existing"]:
                            cur.execute(f"SELECT to_jsonb(t) AS row FROM {name} t ORDER BY to_jsonb(t)::text")
                            final[name]=[r["row"] for r in cur.fetchall()]
                (tmp_path/"sdk-main-model-finally.json").write_text(json.dumps(make_json_safe(final),indent=2),encoding="utf-8")
                (tmp_path/"sdk-main-provider.json").write_text(json.dumps({"phases":phases,"requests":sends},indent=2),encoding="utf-8")
                for name,rows in final.items():
                    if name.endswith("_model_upload"):
                        owned.extend(r["record"]["target"]["storage_uri"] for r in rows)
                    elif name==settings.database.postgres_tool_artifact_table:
                        owned.extend(r["path"] for r in rows if str(r.get("path","")).startswith("rustfs://"))
                owned[:]=sorted(set(owned))
                await queue.close()
                await redis.delete(stream,stream+":dead_letter")
                await redis.aclose()
