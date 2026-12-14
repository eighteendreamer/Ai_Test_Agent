"""Finish the original bound workload across an upgrade or rollback."""
import asyncio
from contextlib import AsyncExitStack,asynccontextmanager
from datetime import datetime
import json
import os

import httpx
import pytest
from redis.asyncio import Redis

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.framework_approval_journal import FrameworkApprovalJournal,framework_approval_tables
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
from src.schemas.framework_approval import FrameworkInterruptLink,approval_value_hash
from src.schemas.runtime_binding import RuntimeBinding
from tests.framework_manifest_trial import remove_trial_redis_state,trial_redis_state
from tests.test_execution_worker_cli import child_environment,isolated_runtime,wait_api
from tests.test_framework_installed_approval import (
    ReleaseProcesses,build_installed_release_pair,database_originals,
    test_new_independent_release_defers_old_approval_and_bound_release_finishes as run_original_handoff,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases


pytestmark=pytest.mark.skipif(any(os.getenv(name)!="1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL","RUN_LIVE_EXECUTION_CLI_TESTS")),
    reason="requires fixed offline wheels, independent releases and authorized local production processes")


def require_late_terminal_ack(current,compatible,task_id):
    def original_event(log,event):
        lines=[line for line in log.splitlines() if event in line]
        assert len(lines)==1, (event,len(lines))
        fields=json.loads(lines[0][lines[0].index("{"):])
        assert fields["task_id"]==task_id
        return fields

    assert "framework_release_artifact_unavailable" in current
    assert "agent_case_delivery_acknowledged" not in current and "redis_task_deferred" not in compatible
    original_event(current,"redis_task_started")
    original_event(compatible,"redis_task_started")
    original_event(current,"redis_task_deferred")
    assert original_event(compatible,"agent_case_delivery_acknowledged")["automatic_replay"] is False


@pytest.mark.parametrize("fault",["duplicate","foreign","different_line","wrong_worker","foreign_defer",
    "foreign_start","repeated_poll","no_compatible_start"])
def test_late_terminal_ack_requires_one_compatible_event_for_original_task(fault):
    started='redis_task_started {"task_id":"original"}\n'
    deferred='redis_task_deferred {"task_id":"original"}'
    current=started+"framework_release_artifact_unavailable\n"+deferred
    ack=started+'agent_case_delivery_acknowledged {"task_id":"original","automatic_replay":false}'
    require_late_terminal_ack(current,ack,"original")
    current,compatible={
        "duplicate":(current,ack+"\n"+ack.removeprefix(started)),
        "foreign":(current,started+ack.removeprefix(started).replace("original","another")),
        "different_line":(current,ack.replace("false","true")+'\nother {"automatic_replay":false}'),
        "wrong_worker":(current+"\n"+ack.removeprefix(started),ack),
        "foreign_defer":(current.replace(deferred,deferred.replace("original","another")),ack),
        "foreign_start":(current.replace("original","another",1),ack),
        "repeated_poll":(started+current,ack),
        "no_compatible_start":(current,ack.removeprefix(started)),
    }[fault]
    with pytest.raises(AssertionError):
        require_late_terminal_ack(current,compatible,"original")


async def observe_resident_handoff(tmp_path,settings,queue,standby,processes,reference_path,delivery,before):
    """Keep both installed CLIs polling. The parent never claims or ACKs."""
    loop=asyncio.get_running_loop()
    idle_ms=settings.orchestration.redis_task_reclaim_idle_ms
    message_id=await queue.enqueue(delivery)
    current_label,old_label="resident-current","resident-compatible"

    def start(pool,label,reference):
        return pool.start(label,"-m","src.cli.run_agent_v2_worker","--worker-id",label,
            "--release-store",str(tmp_path/"releases"),"--release-reference",str(reference))

    async with Redis.from_url(settings.database.redis_url,decode_responses=True) as observer:
        entries=await observer.xrange(queue.stream)
        assert len(entries)==2 and entries[-1][0]==message_id
        assert all(json.loads(fields["payload"])==delivery for _,fields in entries)
        current=start(standby,current_label,reference_path)
        until=loop.time()+180
        while True:
            assert current.poll() is None and loop.time()<until
            rows=await queue.pending()
            if rows:
                pending,=rows
                assert pending["consumer"]==current_label and pending["message_id"]==message_id
                assert pending["times_delivered"]==1
                if pending["time_since_delivered"]>=2*idle_ms:
                    consumers=await observer.xinfo_consumers(queue.stream,queue.group)
                    active,=[row for row in consumers if row["name"]==current_label]
                    if active["idle"]<idle_ms and active["pending"]==1:
                        break
            await asyncio.sleep(.1)
        assert database_originals(settings)==before
        old=start(processes,old_label,settings.deep_agents.release_reference)
        until=loop.time()+180
        while await queue.pending():
            assert current.poll() is None and old.poll() is None and loop.time()<until
            await asyncio.sleep(.1)
        assert current.poll() is None and old.poll() is None
        assert await observer.xrange(queue.stream)==entries
        assert await observer.xlen(queue.stream+":dead_letter")==0
        logs=[]
        for label in (current_label,old_label):
            log=(tmp_path/(label+".stderr")).read_text(encoding="utf-8")
            assert "framework_release_preflight_verified" in log and "Traceback" not in log
            logs.append(log)
        require_late_terminal_ack(*logs,delivery["task_id"])
        assert database_originals(settings)==before
        return {"message_id":message_id,"task_id":delivery["task_id"],"pending_before":pending,
            "polling_consumer":active,"reclaim_idle_ms":idle_ms,"pending_after_ack":0,
            "both_alive_after_ack":True,"original_entries_retained":True,"original_pg_rows_unchanged":True}


@pytest.mark.asyncio
@pytest.mark.parametrize("direction",["upgrade","rollback"])
async def test_bound_old_workload_finishes_before_owned_process_retirement_and_current_standby(
        tmp_path,scoped_installed_releases,direction):
    ports={}
    checkpoints={}
    async with AsyncExitStack() as stack:
        @asynccontextmanager
        async def runtime(directory,**options):
            resources=await stack.enter_async_context(isolated_runtime(directory,**options))
            ports["settings"],ports["processes"]=resources[:2]
            yield resources

        async def pending_probe(settings,processes,queue,sends,phases,references):
            before=database_originals(settings)
            facts=await capture_database_backup_inventory(settings)
            assert facts.schema_version==5 and facts.model_call_activity_captured
            assert facts.approval_application_captured
            bindings={value.binding_id:value for value in facts.runtime_bindings}
            assert len(bindings)==1
            assert all(value.release_reference.model_dump(mode="json")==references[0] for value in bindings.values())
            queued=[value for value in facts.task_references if value.status=="queued"]
            assert len(queued)==1 and queued[0].operation=="case_approval"
            assert queued[0].binding_id in bindings
            assert len(facts.approval_references)==1
            assert facts.approval_references[0].journal_state=="queued"
            assert facts.approval_references[0].journal_application_captured
            assert facts.approval_references[0].journal_applied_at is None
            assert facts.approval_references[0].binding_id in bindings
            assert len(facts.model_call_references)==1 and facts.model_call_references[0].phase=="completed"
            assert before==database_originals(settings)
            assert len(sends)==2 and phases==["planning","graph_tool"]
            checkpoints["pending"]=facts.model_dump(mode="json")
            (tmp_path/"retirement-pending-inventory.json").write_text(facts.model_dump_json(indent=2),encoding="utf-8")

        # Both directions must run the same two immutable runtime revisions,
        # even if HEAD has advanced with documentation or tests only.
        _,material,pythons,prefixes=scoped_installed_releases
        store,archives,sources=await build_installed_release_pair(tmp_path,scoped_installed_releases,
            revision=material["references"][1]["source_revision"])
        assert archives==material["references"]
        if direction=="rollback":
            archives,sources=archives[::-1],sources[::-1]
        await run_original_handoff(tmp_path,scoped_installed_releases,runtime_factory=runtime,
            before_worker_probe=pending_probe,submission_deadline_seconds=900,
            release_pair=(store,archives,sources))
        settings,processes=ports["settings"],ports["processes"]
        assert checkpoints and all(child.poll() is not None for child,*_ in processes.children)
        detail=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
        original=json.loads((tmp_path/"installed-approval-result.json").read_bytes())
        assert detail["run"]["run"]["status"]=="completed" and detail["run"]["items"][0]["status"]=="passed"
        assert detail["provider_requests"]==6 and len(detail["native_messages"])==4
        facts=await capture_database_backup_inventory(settings)
        (tmp_path/"retirement-completed-inventory.json").write_text(facts.model_dump_json(indent=2),encoding="utf-8")
        originals=database_originals(settings)
        (tmp_path/"retirement-completed-database.json").write_text(json.dumps(originals,indent=2),encoding="utf-8")
        assert len(facts.model_call_references)==5 and all(value.phase=="completed" for value in facts.model_call_references)
        assert all(value.status=="completed" for value in facts.task_references)
        approval,=facts.approval_references
        assert approval.status=="approved" and approval.journal_state=="delivered"
        binding=RuntimeBinding.model_validate(detail["binding"])
        journal=FrameworkApprovalJournal(settings)
        with postgres_connect(settings) as connection,connection.cursor() as cursor:
            receipt=journal.get_receipt_in_transaction(cursor,approval.approval_id)
            assert receipt is not None
            (tmp_path/"retirement-applied-receipt.json").write_text(receipt.model_dump_json(indent=2),encoding="utf-8")
            assert receipt.state=="delivered" and receipt.delivered_at is not None and receipt.applied_at is not None
            assert receipt.applied_at>=receipt.delivered_at
            assert facts.approval_application_captured and approval.journal_application_captured
            assert approval.journal_applied_at==receipt.applied_at
            link_row,=originals["public."+framework_approval_tables(settings)[0]]
            link=FrameworkInterruptLink.model_validate(link_row["link"])
            assert link.approval_id==approval.approval_id and link.binding_id==binding.binding_id
            assert journal.require_native_decision_in_transaction(cursor,binding,link,receipt)
            message,native_proof=journal.require_tool_result_in_transaction(cursor,binding,link)
            assert message.tool_call_id==link.tool_call_id and message.status=="success"
            assert receipt.proof["application"]=={**native_proof,"decision_hash":receipt.decision_hash,
                "tool_job_id":detail["job"]["id"],"tool_job_status":"completed",
                "tool_output_hash":approval_value_hash(detail["job"]["output_payload"]),"outcome":"tool_result"}
        assert database_originals(settings)==originals
        assert any(value.result_status=="waiting_approval" for value in facts.task_references)
        # Historical waiting markers are retained originals; this particular
        # Run's final proof and applied successor establish its completion.
        created=datetime.fromisoformat(detail["binding"]["created_at"].replace("Z","+00:00"))
        final=json.loads((tmp_path/"sdk-main-model-finally.json").read_bytes())
        rows,=[value for key,value in final.items() if key.endswith("_model_budget")]
        policy,=[value["policy"] for value in rows]
        assert (datetime.fromisoformat(policy["deadline_at"].replace("Z","+00:00"))-created).total_seconds()==900
        api,=[child for child,out,_ in processes.children if out.name.endswith("sdk-main-api.stdout")]
        port=api.args[api.args.index("--port")+1]
        references=original["references"]
        current_source=sources[1]
        current=settings.model_copy(deep=True)
        current.deep_agents.new_turns_enabled=False
        current.deep_agents.message_submission_policy=None
        current.deep_agents.controlled_case_submission_policy=None
        reference_path=tmp_path/"standby-reference.json"
        reference_path.write_text(json.dumps(references[1]),encoding="utf-8")
        current.deep_agents.release_reference=reference_path
        standby=ReleaseProcesses(tmp_path,current,python=pythons[1],source=current_source,
            store=tmp_path/"releases",reference=references[1])
        before=database_originals(settings)
        (tmp_path/"retirement-standby-database-before.json").write_text(json.dumps(before,indent=2),encoding="utf-8")
        redis=Redis.from_url(settings.database.redis_url)
        stream=settings.orchestration.agent_task_v2_stream
        group=settings.orchestration.agent_task_v2_consumer_group
        assert stream==settings.orchestration.agent_task_stream+":sdk-main-v2"
        queue=RedisTaskQueue(settings.database.redis_url,stream=stream,group=group)
        try:
            # The original main harness already checked zero pending work and
            # deleted its owned stream. Establish an explicit empty standby
            # group through the real queue before measuring its unchanged state.
            assert await redis.exists(stream)==0
            await queue.connect()
            entries=await redis.xrange(stream)
            assert entries==[] and await redis.xpending(stream,group)=={
                "pending":0,"min":None,"max":None,"consumers":[]}
            child=standby.start("retired-current-api","-m","uvicorn","src.main:app",
                "--host","127.0.0.1","--port",port)
            token=settings.api_auth_token.get_secret_value()
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1",
                headers={"Authorization":"Bearer "+token},timeout=60) as client:
                await wait_api(client,child)
                response=await client.get("/runs/"+detail["run"]["run"]["id"])
                assert response.status_code==200 and response.json()==detail["run"]
            empty=standby.start("retired-current-worker","-m","src.cli.run_agent_v2_worker",
                "--once","--worker-id","retired-current-standby","--release-store",str(tmp_path/"releases"),
                "--release-reference",str(reference_path))
            assert await standby.wait(empty,timeout=180)==0
            assert await redis.xrange(stream)==entries and (await redis.xpending(stream,group))["pending"]==0
        finally:
            await standby.close()
            await queue.close()
            await redis.delete(stream,stream+":dead_letter")
            await redis.aclose()
        assert all(child.poll() is not None for child,*_ in standby.children)
        after=database_originals(settings)
        (tmp_path/"retirement-standby-database-after.json").write_text(json.dumps(after,indent=2),encoding="utf-8")
        assert after==before
        proofs={}
        for label in ("retired-current-api","retired-current-worker"):
            proof=json.loads((tmp_path/(label+".release.json")).read_bytes())
            assert proof["release_reference"]==references[1] and proof["prefix"]==str(prefixes[1])
            assert proof["source_root"]==str(current_source)
            assert proof["dependency_count"]==len(material["observations"][1]["dependencies"])
            assert proof["src_module_count"]>100
            assert proof["phase"]==("imports_checked" if label.endswith("-api") else "returned")
            assert not proof["new_turns_enabled"] and not proof["case_policy_configured"]
            assert not proof["message_policy_configured"]
            stderr=(tmp_path/(label+".stderr")).read_text(encoding="utf-8")
            assert "framework_release_preflight_verified" in stderr
            assert references[1]["source_revision"] in stderr and references[1]["archive_sha256"] in stderr
            proofs[label]=proof
        (tmp_path/"owned-worker-retirement-result.json").write_text(json.dumps({
            "direction":direction,"bound_release":references[0],"standby_release":references[1],
            "references":references,"old_owned_processes":[{"pid":child.pid,"returncode":child.poll()}
                for child,*_ in processes.children],
            "pending_approval_before_original_completion":True,"model_attempts_completed":5,
            "historical_wait_markers_retained":True,"current_standby":proofs,
            "all_original_pg_rows_preserved_after_standby":True,"standby_initial_pending_deliveries":0,
            "original_helper_owned_stream_cleanup_verified":True,
            "production_routing_changed":False,"scope":"owned local bound workload and processes only",
            "production_wide_retirement_proven":False},indent=2),encoding="utf-8")

        # A zero-work standby does not prove that a delayed outbox delivery
        # can be consumed by this standby artifact. Publish the exact original,
        # then retain the compatible artifact for its read-only terminal ACK.
        approval_task,=[value for value in facts.task_references if value.operation=="case_approval"]
        with postgres_connect(settings) as connection,connection.cursor() as cursor:
            cursor.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                "WHERE stream=%s AND payload->>'task_id'=%s ORDER BY id LIMIT 1",(stream,approval_task.task_id))
            delivery=cursor.fetchone()["payload"]
        assert delivery["runtime_binding"]==detail["binding"] and delivery["task_id"]==approval_task.task_id
        (tmp_path/"retirement-late-original-delivery.json").write_text(json.dumps(delivery,indent=2),encoding="utf-8")
        original_settings=settings.model_copy(deep=True)
        original_settings.deep_agents.new_turns_enabled=False
        original_settings.deep_agents.message_submission_policy=None
        original_settings.deep_agents.controlled_case_submission_policy=None
        processes.env=child_environment(original_settings)
        before=database_originals(settings)
        (tmp_path/"retirement-late-database-before.json").write_text(json.dumps(before,indent=2),encoding="utf-8")
        redis=Redis.from_url(settings.database.redis_url)
        queue=RedisTaskQueue(settings.database.redis_url,stream=stream,group=group)
        try:
            assert await redis.exists(stream)==0
            await queue.connect()
            message_id=await queue.enqueue(delivery)
            entries=await redis.xrange(stream)
            assert len(entries)==1
            incompatible=standby.start("retired-late-current","-m","src.cli.run_agent_v2_worker",
                "--once","--worker-id","retired-late-current","--release-store",str(tmp_path/"releases"),
                "--release-reference",str(reference_path))
            assert await standby.wait(incompatible,timeout=180)==0
            deferred=database_originals(settings)
            (tmp_path/"retirement-late-database-deferred.json").write_text(json.dumps(deferred,indent=2),encoding="utf-8")
            assert deferred==before and await redis.xrange(stream)==entries
            pending,=await queue.pending()
            assert pending["message_id"]==message_id and pending["consumer"]=="retired-late-current"
            assert pending["times_delivered"]==1 and await redis.xlen(stream+":dead_letter")==0
            (tmp_path/"retirement-late-pending.json").write_text(json.dumps(pending,indent=2),encoding="utf-8")
            current_stderr=(tmp_path/"retired-late-current.stderr").read_text(encoding="utf-8")
            assert "framework_release_artifact_unavailable" in current_stderr and "redis_task_deferred" in current_stderr
            # Observe the existing fixture's actual Redis idle requirement;
            # never shorten it, edit a lease, or reclaim in the parent process.
            until=asyncio.get_running_loop().time()+5
            while pending["time_since_delivered"]<settings.orchestration.redis_task_reclaim_idle_ms:
                assert asyncio.get_running_loop().time()<until
                await asyncio.sleep(.05)
                pending,=await queue.pending()
            compatible=processes.start("retired-late-compatible","-m","src.cli.run_agent_v2_worker",
                "--once","--worker-id","retired-late-compatible","--release-store",str(tmp_path/"releases"),
                "--release-reference",str(settings.deep_agents.release_reference))
            assert await processes.wait(compatible,timeout=180)==0
            acknowledged=database_originals(settings)
            (tmp_path/"retirement-late-database-acknowledged.json").write_text(json.dumps(acknowledged,indent=2),encoding="utf-8")
            assert acknowledged==before and not await queue.pending()
            assert await redis.xrange(stream)==entries and await redis.xlen(stream+":dead_letter")==0
            stderr=(tmp_path/"retired-late-compatible.stderr").read_text(encoding="utf-8")
            require_late_terminal_ack(current_stderr,stderr,approval_task.task_id)
            overlap=await observe_resident_handoff(tmp_path,settings,queue,standby,processes,
                reference_path,delivery,before)
        finally:
            await standby.close()
            await processes.close()
            await queue.close()
            await redis.delete(stream,stream+":dead_letter")
            await redis.aclose()
        assert all(child.poll() is not None for child,*_ in (*processes.children,*standby.children))
        assert database_originals(settings)==before
        for label,number in (("resident-current",1),("resident-compatible",0)):
            # Resident CLI processes have no --once exit. Only stop our two
            # test processes after observing the ACK and both live consumers.
            proof=json.loads((tmp_path/(label+".release.json")).read_bytes())
            assert proof["phase"]=="imports_checked" and proof["release_reference"]==references[number]
            assert proof["source_root"]==str(current_source if number else processes.source)
            assert proof["prefix"]==str(prefixes[number]) and proof["src_module_count"]>100
            assert proof["dependency_count"]==len(material["observations"][number]["dependencies"])
            assert not any(proof[key] for key in ("new_turns_enabled","case_policy_configured","message_policy_configured"))
            log=(tmp_path/(label+".stderr")).read_text(encoding="utf-8")
            assert references[number]["source_revision"] in log and references[number]["archive_sha256"] in log
            overlap[label]=proof
        overlap["direction"]=direction
        (tmp_path/"resident-worker-handoff.json").write_text(json.dumps(overlap,indent=2),encoding="utf-8")
        late_proofs={}
        for label,number in (("retired-late-current",1),("retired-late-compatible",0)):
            proof=json.loads((tmp_path/(label+".release.json")).read_bytes())
            source=current_source if number else processes.source
            assert proof["release_reference"]==references[number] and proof["prefix"]==str(prefixes[number])
            assert proof["source_root"]==str(source) and proof["phase"]=="returned"
            assert proof["dependency_count"]==len(material["observations"][number]["dependencies"])
            assert proof["src_module_count"]>100
            assert not any(proof[key] for key in ("new_turns_enabled","case_policy_configured","message_policy_configured"))
            late_proofs[label]=proof
        # The old and current workers are stopped. Only release derived state
        # belonging to this database after checking the original late ACK.
        async with Redis.from_url(settings.database.redis_url) as redis:
            keys=trial_redis_state(settings,facts.session_ids)
            assert len(facts.session_ids)==3 and await redis.exists(*keys)==5
            removed=await remove_trial_redis_state(redis,settings,facts.session_ids)
            assert removed==5
        (tmp_path/"owned-worker-late-delivery-result.json").write_text(json.dumps({
            "direction":direction,"bound_release":references[0],"standby_release":references[1],
            "references":references,"delivery_message_id":message_id,"task_id":approval_task.task_id,
            "original_task_defer_count":1,"compatible_terminal_ack_count":1,"redis_trial_keys_removed":removed,
            "current_artifact_deferred":True,"compatible_artifact_terminal_acknowledged":True,
            "original_stream_entry_retained":True,"all_original_pg_rows_unchanged":True,
            "no_new_execution_attempt_or_model_call":True,"pending_after_ack":0,"processes":late_proofs,
            "automatic_compatibility_routing_proven":False,"production_wide_retirement_proven":False},
            indent=2),encoding="utf-8")
        # Compare the actual binding and live processes to the original offline
        # archives, independently of how the handoff assigned their roles.
        previous,candidate=material["references"]
        bound,standby_ref=(previous,candidate) if direction=="upgrade" else (candidate,previous)
        assert detail["binding"]["release_reference"]==bound
        assert overlap["resident-compatible"]["release_reference"]==bound
        assert overlap["resident-current"]["release_reference"]==standby_ref
        assert references==[bound,standby_ref]
