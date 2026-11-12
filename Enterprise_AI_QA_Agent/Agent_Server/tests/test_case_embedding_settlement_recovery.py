"""Settlement-only lineage uses the original embedding job and existing outbox/worker."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import threading
import multiprocessing
import queue
from time import monotonic
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue, QueuedTask
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.embedding_task_handler import EmbeddingTaskHandler
from tests.test_case_embedding_application import case_vector_job, handler
from tests.test_embedding_job_recovery import embedding_job, row
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_case_embedding_reconciliation import originals,cli_environment
from src.schemas.case_embedding_operation import CaseEmbeddingRequest
from tests.test_case_embedding_replica import case_replica,replica_handler
from src.schemas.embedding_task import parse_embedding_task,TestCaseEmbeddingTask as EmbeddingTask
from src.runtime.case_embedding_settlement_recovery import CaseEmbeddingSettlements
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.core.config import Settings
from src.core.log_format import ContextFilter,ContextFormatter,LOG_FORMAT
from src.schemas.framework_approval import approval_value_hash


@pytest_asyncio.fixture
async def settlement_job(case_replica):
    h=case_replica
    suffix=uuid4().hex[:12]
    h.settings.database.postgres_task_outbox_table="case_apply_outbox_"+suffix
    h.stream="qa:test:embedding-settlement:"+suffix
    h.outbox=PostgresTaskOutbox(h.settings)
    h.queue=RedisTaskQueue(h.settings.database.redis_url,stream=h.stream,group="settlement",retention_seconds=0)
    try:
        await h.outbox.initialize()
        assert await h.outbox.enqueue(event_key="embedding:"+h.payload["task_id"],stream=h.stream,payload=h.payload)
        await h.queue.connect()
        yield h
    finally:
        if h.queue._client is not None:
            await h.queue._client.delete(h.stream,h.stream+":dead_letter")
        await h.queue.close()
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_task_outbox_table}")


async def interrupted_completion(h,endpoint,*,replica_required=False):
    worker=replica_handler(h,endpoint) if replica_required else handler(h,endpoint)
    async def missing_completion(*args,**kwargs):
        raise ConnectionError("controlled interruption before original completion")
    worker._jobs.complete=missing_completion
    with pytest.raises(ConnectionError):
        await worker(QueuedTask("1-0",h.payload))
    assert row(h)["status"]=="recovery_required"
    assert row(h)["recovery_phase"]==("replicating" if replica_required else "persisted")


@pytest.mark.asyncio
@pytest.mark.parametrize("replica_required",[False,True])
async def test_admission_creates_one_settlement_successor_and_outbox_without_changing_original(settlement_job,replica_required):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint,replica_required=replica_required)
        original=row(h)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        assert successor.execution_kind=="settlement_only" and successor.status=="queued"
        assert successor.settlement_admission.origin_task_id==h.payload["task_id"]
        assert successor.settlement_admission.origin_attempt==original["attempts"]
        assert successor.provider_operation is None and successor.completion_receipt is None
        repeated=await h.jobs.ensure_settlement(h.payload["task_id"])
        assert repeated==successor and row(h)==original and len(endpoint.requests)==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
                ("embedding:"+successor.task_id,))
            payload=cur.fetchone()["payload"]
            assert payload["schema_version"]==2 and payload["execution_kind"]=="settlement_only"
            assert payload["settlement_admission"]==successor.settlement_admission.model_dump(mode="json")
            assert payload["trace_id"]==h.payload["trace_id"] and payload["request_id"]==h.payload["request_id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("replica_required",[False,True])
async def test_existing_relay_and_worker_settle_without_entering_embedding_or_resetting_original(settlement_job,replica_required):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint,replica_required=replica_required)
        original=row(h)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        assert await h.outbox.relay_once(h.queue,limit=10)==2
        async def forbidden(**kwargs):
            raise AssertionError("settlement-only task entered embedding execution")
        service=SimpleNamespace(index_active_version=forbidden)
        consumer=RedisTaskWorker(h.queue,consumer="settlement-worker",handler=EmbeddingTaskHandler(service,h.jobs,
            worker_id="settlement-worker"),block_ms=5,reclaim_idle_ms=1000,retry_base_ms=1,retry_max_ms=1)
        consumed=0
        for _ in range(2):
            consumed+=await consumer.run_once()
        assert consumed==2
        completed=await h.jobs.get(successor.task_id)
        assert completed.status=="completed" and completed.settlement_receipt is not None
        assert completed.settlement_receipt.origin_task_id==h.payload["task_id"]
        assert row(h)==original and len(endpoint.requests)==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
                ("embedding:"+successor.task_id,))
            payload=cur.fetchone()["payload"]
        before=completed
        await h.queue.enqueue(payload)
        assert await consumer.run_once()==1
        assert await h.jobs.get(successor.task_id)==before and row(h)==original and len(endpoint.requests)==1


async def successor_payload(h,task_id):
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",("embedding:"+task_id,))
        return cur.fetchone()["payload"]


def forbidden_service():
    async def forbidden(**kwargs):
        raise AssertionError("settlement entered embedding execution")
    return SimpleNamespace(index_active_version=forbidden)


@pytest.mark.asyncio
async def test_independent_cli_previews_without_initialization_and_admits_without_redis_or_model(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        before=originals(h)
        environment=cli_environment(h)
        environment["DATABASE__POSTGRES_TASK_OUTBOX_TABLE"]=h.settings.database.postgres_task_outbox_table
        command=[sys.executable,"-m","src.cli.recover_case_embedding_completion","--task-id",h.payload["task_id"]]
        preview=await asyncio.to_thread(subprocess.run,command,env=environment,capture_output=True,text=True,encoding="utf-8",timeout=30)
        assert preview.returncode==0,(preview.stdout,preview.stderr)
        assert json.loads(preview.stdout)["execute"] is False and originals(h)==before
        result=await asyncio.to_thread(subprocess.run,command+["--execute"],env=environment,capture_output=True,
            text=True,encoding="utf-8",timeout=30)
        assert result.returncode==0,(result.stdout,result.stderr)
        report=json.loads(result.stdout)
        assert report["scope"]=="settlement_admission_only" and report["successor_task_id"]
        assert row(h)==before[h.jobs._table][0]["record"] and len(endpoint.requests)==1
        for private in ("Valid login","must-not-leak","vectors","fixture-local-http-only","invocation_id"):
            assert private not in result.stdout+result.stderr


@pytest.mark.asyncio
async def test_readonly_report_distinguishes_settlement_from_provider_or_original_completion(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        pending=await h.vectors.reconcile_application(successor.task_id)
        assert pending.execution_kind=="settlement_only" and pending.status=="settlement_pending"
        assert pending.origin_task_id==h.payload["task_id"] and not pending.provider_recorded
        await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(
            QueuedTask("2-0",await successor_payload(h,successor.task_id)))
        before=originals(h)
        report=await h.vectors.reconcile_application(successor.task_id)
        assert report.status=="settled" and report.settlement_recorded and not report.completion_recorded
        assert originals(h)==before and row(h)["status"]=="recovery_required" and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind",["","future-kind"])
async def test_unknown_kind_never_acquires_a_normal_embedding_claim(settlement_job,kind):
    h=settlement_job
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET execution_kind=%s",(kind,))
    before=originals(h)
    with pytest.raises(ValueError,match="kind"):
        await h.jobs.begin(h.payload["task_id"],worker_id="normal-worker")
    assert originals(h)==before


@pytest.mark.asyncio
async def test_settlement_claim_cannot_prepare_provider_or_complete_through_normal_ports(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        with pytest.raises(ValueError,match="kind"):
            await h.jobs.begin(successor.task_id,worker_id="normal")
        claim=await h.jobs.begin(successor.task_id,worker_id="settler",execution_kind="settlement_only")
        before=originals(h)
        assert not await h.jobs.progress(claim.task_id,worker_id=claim.worker_id,expected_attempt=claim.attempts,
            status="embedding",embedding_version=None,embedding_dimension=None)
        with pytest.raises(RuntimeError,match="claim"):
            await h.jobs.prepare_completion_intent(claim,replica_required=False)
        request=CaseEmbeddingRequest.build("fixture",environment="qa",mode_key="api_testing",config=endpoint.config)
        with pytest.raises(RuntimeError,match="claim"):
            await h.jobs.prepare_provider_operation(claim,request)
        assert not await h.jobs.complete(claim.task_id,worker_id=claim.worker_id,expected_attempt=claim.attempts,
            status="completed",embedding_version=successor.settlement_admission.embedding_version,
            embedding_dimension=2,redis_key=None)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["producer_missing","producer_scope","application","scope","source","inactive","attempt","kind_contradiction"])
async def test_unproven_original_cannot_create_settlement_lineage(settlement_job,change):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            if change=="producer_missing":
                cur.execute(f"DELETE FROM {h.settings.database.postgres_task_outbox_table}")
            elif change=="producer_scope":
                cur.execute(f"UPDATE {h.settings.database.postgres_task_outbox_table} SET payload=jsonb_set(payload,'{{project_id}}','\"other-project\"')")
            elif change=="application":
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=NULL")
            elif change=="scope":
                cur.execute(f"UPDATE {h.jobs._table} SET completion_intent=NULL")
            elif change=="attempt":
                cur.execute(f"UPDATE {h.jobs._table} SET attempts=attempts+1")
            elif change=="kind_contradiction":
                cur.execute(f"UPDATE {h.jobs._table} SET settlement_admission='{{}}'::jsonb")
            elif change=="source":
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"different\"')")
            else:
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
        before=originals(h)
        with pytest.raises((RuntimeError,ValueError)):
            await h.jobs.ensure_settlement(h.payload["task_id"])
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_changed_receipt_worker_is_rejected_by_job_and_readonly(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(
            QueuedTask("2-0",await successor_payload(h,successor.task_id)))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET settlement_receipt=jsonb_set(settlement_receipt,'{{worker_id}}','\"different\"') WHERE task_id=%s",
                (successor.task_id,))
        before=originals(h)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.get(successor.task_id)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.vectors.reconcile_application(successor.task_id)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_concurrent_admissions_share_the_original_job_lock_and_single_outbox(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        original=row(h)
        stores=[PostgresEmbeddingJobStore(h.settings) for _ in range(3)]
        results=await asyncio.gather(*(jobs.ensure_settlement(h.payload["task_id"]) for jobs in stores))
        assert results[0]==results[1]==results[2] and row(h)==original and len(endpoint.requests)==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS total FROM {h.jobs._table}")
            assert cur.fetchone()["total"]==2
            cur.execute(f"SELECT count(*) AS total FROM {h.settings.database.postgres_task_outbox_table}")
            assert cur.fetchone()["total"]==2


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome",["unknown","active_owner","already_completed","missing_replica"])
async def test_no_settlement_for_unknown_live_or_completed_original(settlement_job,outcome):
    from tests.test_case_embedding_application import prepared_application
    h=settlement_job
    with embedding_endpoint("openai",outcome=500 if outcome=="unknown" else 200) as endpoint:
        if outcome=="unknown":
            with pytest.raises(Exception):
                await handler(h,endpoint)(QueuedTask("1-0",h.payload))
        elif outcome=="active_owner":
            await prepared_application(h,endpoint)
        elif outcome=="already_completed":
            await handler(h,endpoint)(QueuedTask("1-0",h.payload))
        else:
            await interrupted_completion(h,endpoint,replica_required=True)
            with postgres_connect(h.settings) as conn,conn.cursor() as cur:
                cur.execute(f"UPDATE {h.jobs._table} SET vector_replica=NULL")
        before=originals(h)
        with pytest.raises((ValueError,RuntimeError)):
            await h.jobs.ensure_settlement(h.payload["task_id"])
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_admission_and_outbox_rollback_as_one_transaction(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"ALTER TABLE {h.settings.database.postgres_task_outbox_table} ADD CONSTRAINT reject_successor CHECK ((payload->>'schema_version')::int<>2)")
        before=originals(h)
        with pytest.raises(Exception,match="reject_successor"):
            await h.jobs.ensure_settlement(h.payload["task_id"])
        assert originals(h)==before and len(endpoint.requests)==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"ALTER TABLE {h.settings.database.postgres_task_outbox_table} DROP CONSTRAINT reject_successor")
        assert (await h.jobs.ensure_settlement(h.payload["task_id"])).status=="queued"
        assert row(h)==before[h.jobs._table][0]["record"]


@pytest.mark.asyncio
async def test_original_change_after_admission_requires_reconciliation_not_execution(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        payload=await successor_payload(h,successor.task_id)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET last_error_type='changed-after-admission' WHERE task_id=%s",(h.payload["task_id"],))
        original=row(h)
        with pytest.raises(ValueError,match="facts changed"):
            await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(QueuedTask("2-0",payload))
        rejected=await h.jobs.get(successor.task_id)
        assert rejected.status=="recovery_required" and rejected.recovery_phase=="claimed"
        assert rejected.settlement_receipt is None and row(h)==original and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_second_owner_can_only_settle_and_old_same_worker_attempt_is_fenced(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        command=parse_embedding_task(await successor_payload(h,successor.task_id))
        original=row(h)
        old=await h.jobs.begin(successor.task_id,worker_id="same-worker",execution_kind="settlement_only")
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE task_id=%s",(successor.task_id,))
        current=await h.jobs.begin(successor.task_id,worker_id="same-worker",execution_kind="settlement_only")
        before=originals(h)
        assert current.attempts==2 and old.attempts==1
        assert not await h.jobs.complete_settlement(command,old)
        assert not await h.jobs.fail(successor.task_id,worker_id=old.worker_id,expected_attempt=old.attempts,error_type="Stale")
        assert originals(h)==before
        assert await h.jobs.complete_settlement(command,current)
        terminal=await h.jobs.get(successor.task_id)
        assert terminal.settlement_receipt.execution_attempt==2 and row(h)==original and len(endpoint.requests)==1
        assert await h.jobs.begin(successor.task_id,worker_id="other",execution_kind="settlement_only") is None


@pytest.mark.asyncio
async def test_waiting_for_original_lock_does_not_extend_successor_lease(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        command=parse_embedding_task(await successor_payload(h,successor.task_id))
        claim=await h.jobs.begin(successor.task_id,worker_id="settler",execution_kind="settlement_only")
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '2 seconds' WHERE task_id=%s",(successor.task_id,))
        before=originals(h)
        with postgres_connect(h.settings) as held,held.cursor() as lock:
            lock.execute(f"SELECT task_id FROM {h.jobs._table} WHERE task_id=%s FOR UPDATE",(h.payload["task_id"],))
            pending=asyncio.create_task(h.jobs.complete_settlement(command,claim))
            deadline=monotonic()+5
            while True:
                with postgres_connect(h.settings) as observer,observer.cursor() as cur:
                    cur.execute("SELECT count(*) AS total FROM pg_stat_activity WHERE wait_event_type='Lock' AND query LIKE %s",(f"%{h.jobs._table}%",))
                    blocked=cur.fetchone()["total"]
                if blocked:
                    break
                assert monotonic()<deadline,"settlement did not wait for original job lock"
                await asyncio.sleep(.01)
            lock.execute("SELECT pg_sleep(2.1)")
        assert not await asyncio.wait_for(pending,5)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_delivery_tamper_and_legacy_worker_never_gain_a_claim(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        payload=await successor_payload(h,successor.task_id)
        before=originals(h)
        with pytest.raises(ValueError):
            EmbeddingTask.model_validate(payload)
        for candidate in ({**payload,"trace_id":"different"},{**payload,"project_id":"different"},
            {**payload,"schema_version":3}):
            with pytest.raises(ValueError):
                await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(QueuedTask("2-0",candidate))
            assert originals(h)==before
        normal={k:v for k,v in payload.items() if k not in {"execution_kind","settlement_admission"}}
        normal["schema_version"]=1
        with pytest.raises(ValueError,match="kind"):
            await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="normal")(QueuedTask("2-0",normal))
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("completed",[False,True])
@pytest.mark.parametrize("field",["project_id","source_id"])
async def test_successor_source_is_bound_for_execution_and_historical_readers(settlement_job,completed,field):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        if completed:
            await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(
                QueuedTask("2-0",await successor_payload(h,successor.task_id)))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET {field}='different' WHERE task_id=%s",(successor.task_id,))
        before=originals(h)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.get(successor.task_id)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.vectors.reconcile_application(successor.task_id)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("port",["intent","provider"])
async def test_normal_claim_cannot_prepare_effects_with_contradictory_settlement_evidence(settlement_job,port):
    h=settlement_job
    claim=await h.jobs.begin(h.payload["task_id"],worker_id="normal")
    if port=="provider":
        await h.jobs.prepare_completion_intent(claim,replica_required=False)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(f"UPDATE {h.jobs._table} SET settlement_admission='{{}}'::jsonb")
    before=originals(h)
    with embedding_endpoint("openai",outcome=200) as endpoint:
        with pytest.raises(ValueError,match="settlement evidence"):
            if port=="intent":
                await h.jobs.prepare_completion_intent(claim,replica_required=False)
            else:
                request=CaseEmbeddingRequest.build("fixture",environment="qa",mode_key="api_testing",config=endpoint.config)
                await h.jobs.prepare_provider_operation(claim,request)
        assert originals(h)==before and not endpoint.requests


@pytest.mark.asyncio
async def test_admission_commit_ack_loss_reuses_exact_successor_and_outbox(settlement_job,monkeypatch,caplog):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        original=row(h)
        admit=CaseEmbeddingSettlements.admit
        committed=[]
        def lost_ack(self,*args):
            committed.append(admit(self,*args))
            raise ConnectionError("private admission ACK body")
        monkeypatch.setattr(CaseEmbeddingSettlements,"admit",lost_ack)
        caplog.set_level("INFO")
        with pytest.raises(ConnectionError):
            await h.jobs.ensure_settlement(h.payload["task_id"])
        before=originals(h)
        payload=await successor_payload(h,committed[0].task_id)
        monkeypatch.setattr(CaseEmbeddingSettlements,"admit",admit)
        assert await h.jobs.ensure_settlement(h.payload["task_id"])==committed[0]
        assert await successor_payload(h,committed[0].task_id)==payload
        assert originals(h)==before and row(h)==original and len(endpoint.requests)==1
        record=next(r for r in caplog.records if r.message=="case_embedding_settlement_admission_unconfirmed")
        ContextFilter().filter(record)
        output=ContextFormatter(LOG_FORMAT).format(record)
        assert record.error_type=="ConnectionError" and h.payload["task_id"] in output
        assert "private admission ACK body" not in output


@pytest.mark.asyncio
async def test_settlement_commit_ack_loss_preserves_receipt_and_duplicate_only_acknowledges(settlement_job,monkeypatch,caplog):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        original=row(h)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        payload=await successor_payload(h,successor.task_id)
        complete=CaseEmbeddingSettlements.complete
        def lost_ack(self,*args):
            assert complete(self,*args)
            raise ConnectionError("private settlement ACK body")
        monkeypatch.setattr(CaseEmbeddingSettlements,"complete",lost_ack)
        caplog.set_level("INFO")
        worker=EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")
        with pytest.raises(ConnectionError):
            await worker(QueuedTask("2-0",payload))
        settled=await h.jobs.get(successor.task_id)
        assert settled.status=="completed" and settled.settlement_receipt is not None
        before=originals(h)
        await worker(QueuedTask("3-0",payload))
        assert originals(h)==before and row(h)==original and len(endpoint.requests)==1
        record=next(r for r in caplog.records if r.message=="case_embedding_settlement_unconfirmed")
        ContextFilter().filter(record)
        output=ContextFormatter(LOG_FORMAT).format(record)
        assert record.error_type=="ConnectionError" and successor.task_id in output
        assert "private settlement ACK body" not in output


@pytest.mark.asyncio
async def test_actual_cancel_after_settlement_commit_retains_terminal_and_reports_unconfirmed(settlement_job,monkeypatch,caplog):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        original=row(h)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        payload=await successor_payload(h,successor.task_id)
        complete=CaseEmbeddingSettlements.complete
        entered,release,finished=threading.Event(),threading.Event(),threading.Event()
        def paused(self,*args):
            try:
                assert complete(self,*args)
                entered.set()
                assert release.wait(15),"settlement waiter was not released"
                return True
            finally:
                finished.set()
        monkeypatch.setattr(CaseEmbeddingSettlements,"complete",paused)
        caplog.set_level("INFO")
        worker=EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")
        pending=asyncio.create_task(worker(QueuedTask("2-0",payload)))
        try:
            assert await asyncio.to_thread(entered.wait,15)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            release.set()
            await asyncio.gather(pending,return_exceptions=True)
            assert await asyncio.to_thread(finished.wait,5)
        settled=await h.jobs.get(successor.task_id)
        assert settled.status=="completed" and settled.settlement_receipt is not None
        before=originals(h)
        await worker(QueuedTask("3-0",payload))
        assert originals(h)==before and row(h)==original and len(endpoint.requests)==1
        record=next(r for r in caplog.records if r.message=="case_embedding_settlement_unconfirmed")
        assert record.error_type=="CancelledError" and record.task_id==successor.task_id


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["original_job","source","producer","successor_source"])
async def test_settlement_post_update_drift_rolls_back_the_whole_transaction(settlement_job,change):
    h=settlement_job
    function="case_apply_settlement_"+uuid4().hex[:12]
    try:
        with embedding_endpoint("openai",outcome=200) as endpoint:
            await interrupted_completion(h,endpoint)
            successor=await h.jobs.ensure_settlement(h.payload["task_id"])
            command=parse_embedding_task(await successor_payload(h,successor.task_id))
            claim=await h.jobs.begin(successor.task_id,worker_id="settler",execution_kind="settlement_only")
            mutations={
                "original_job":f"UPDATE {h.jobs._table} SET last_error_type='changed-by-trigger' WHERE task_id=NEW.settlement_admission->>'origin_task_id';",
                "source":f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"changed-by-trigger\"');",
                "producer":f"UPDATE {h.settings.database.postgres_task_outbox_table} SET payload=jsonb_set(payload,'{{trace_id}}','\"changed-by-trigger\"') WHERE event_key='embedding:'||(NEW.settlement_admission->>'origin_task_id');",
                "successor_source":f"UPDATE {h.jobs._table} SET project_id='changed-by-trigger' WHERE task_id=NEW.task_id;"}
            with postgres_connect(h.settings) as conn,conn.cursor() as cur:
                cur.execute(f"""CREATE FUNCTION {function}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN
                    IF NEW.settlement_receipt IS NOT NULL AND OLD.settlement_receipt IS NULL THEN {mutations[change]} END IF;
                    RETURN NEW; END $$""")
                cur.execute(f"CREATE TRIGGER reject_drift AFTER UPDATE ON {h.jobs._table} FOR EACH ROW EXECUTE FUNCTION {function}()")
            before=originals(h)
            original_delivery=await successor_payload(h,h.payload["task_id"])
            with pytest.raises(ValueError):
                await h.jobs.complete_settlement(command,claim)
            assert originals(h)==before and len(endpoint.requests)==1
            assert await successor_payload(h,h.payload["task_id"])==original_delivery
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS reject_drift ON {h.jobs._table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


def settlement_producer(settings_data,origin_task_id,stream,window,entered,trace):
    async def run():
        settings=Settings.model_validate(settings_data)
        jobs=PostgresEmbeddingJobStore(settings)
        successor=await jobs.ensure_settlement(origin_task_id)
        trace.put("settlement_admitted")
        if window=="admitted":
            entered.set()
            threading.Event().wait()
        complete=CaseEmbeddingSettlements.complete
        def paused(self,*args):
            trace.put("settlement_claimed")
            if window=="committed":
                assert complete(self,*args)
                trace.put("settlement_committed")
            entered.set()
            threading.Event().wait()
        CaseEmbeddingSettlements.complete=paused
        delivery=RedisTaskQueue(settings.database.redis_url,stream=stream,group="settlement",retention_seconds=0)
        await delivery.connect()
        try:
            assert await PostgresTaskOutbox(settings).relay_once(delivery,limit=10)==2
            worker=RedisTaskWorker(delivery,consumer="independent-settler",
                handler=EmbeddingTaskHandler(forbidden_service(),jobs,worker_id="independent-settler"),
                block_ms=5,reclaim_idle_ms=1000,retry_base_ms=1,retry_max_ms=1)
            for _ in range(2):
                await worker.run_once()
            raise AssertionError(f"settlement missed {window}: {successor.task_id}")
        finally:
            await delivery.close()
    trace.put("producer_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["admitted","claimed","committed"])
async def test_independent_worker_kill_recovers_only_settlement_via_existing_delivery(settlement_job,window,request):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        original=row(h)
        ctx=multiprocessing.get_context("spawn")
        entered,trace=ctx.Event(),ctx.Queue()
        process=ctx.Process(target=settlement_producer,args=(h.settings.model_dump(mode="json"),
            h.payload["task_id"],h.stream,window,entered,trace))
        process.start()
        try:
            reached=await asyncio.to_thread(entered.wait,25)
            events=[]
            while True:
                try:
                    events.append(trace.get_nowait())
                except queue.Empty:
                    break
            request.node.user_properties.append(("producer_trace",json.dumps(events)))
            assert reached,f"settlement missed {window}; exit={process.exitcode}; trace={events}"
            successor=await h.jobs.ensure_settlement(h.payload["task_id"])
            assert successor.status=={"admitted":"queued","claimed":"claimed","committed":"completed"}[window]
            assert (successor.settlement_receipt is not None)==(window=="committed")
            if window!="admitted":
                assert (await h.queue._client.xpending(h.stream,h.queue.group))["pending"]==1
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join,10)
            trace.close()
        assert not process.is_alive() and process.exitcode!=0
        if window=="claimed":
            with postgres_connect(h.settings) as conn,conn.cursor() as cur:
                cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE task_id=%s",(successor.task_id,))
        before=originals(h)
        assert await h.outbox.relay_once(h.queue,limit=10)==(2 if window=="admitted" else 0)
        consumer=RedisTaskWorker(h.queue,consumer="replacement-settler",
            handler=EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="replacement-settler"),
            block_ms=5,reclaim_idle_ms=1,retry_base_ms=1,retry_max_ms=1)
        consumed=0
        for _ in range(2):
            consumed+=await consumer.run_once()
        assert consumed==(2 if window=="admitted" else 1)
        settled=await h.jobs.get(successor.task_id)
        assert settled.status=="completed" and settled.settlement_receipt is not None
        assert settled.attempts==(2 if window=="claimed" else 1)
        if window=="committed":
            assert originals(h)==before
        assert row(h)==original and len(endpoint.requests)==1
        assert (await h.queue._client.xpending(h.stream,h.queue.group))["pending"]==0


@pytest.mark.asyncio
@pytest.mark.parametrize("status",["superseded","embedding"])
async def test_settlement_kind_cannot_inherit_a_normal_embedding_terminal_or_effect_phase(settlement_job,status):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET status=%s WHERE task_id=%s",(status,successor.task_id))
        before=originals(h)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.get(successor.task_id)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.vectors.reconcile_application(successor.task_id)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("field",["operation_sha256","application_sha256","intent_sha256","origin_sha256","producer_sha256"])
async def test_rehashed_admission_cannot_replace_original_effect_facts(settlement_job,field):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        claim=await h.jobs.begin(successor.task_id,worker_id="settler",execution_kind="settlement_only")
        payload=await successor_payload(h,successor.task_id)
        admission=payload["settlement_admission"]
        admission[field]="0"*64
        admission["asset_sha256"]=approval_value_hash({k:v for k,v in admission.items() if k!="asset_sha256"})
        command=parse_embedding_task(payload)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET settlement_admission=%s::jsonb WHERE task_id=%s",
                (json.dumps(admission),successor.task_id))
            cur.execute(f"UPDATE {h.settings.database.postgres_task_outbox_table} SET payload=%s::jsonb WHERE event_key=%s",
                (json.dumps(payload),"embedding:"+successor.task_id))
        before=originals(h)
        with pytest.raises(ValueError,match="facts changed"):
            await h.jobs.complete_settlement(command,claim)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["missing","future_version","hash"])
async def test_malformed_admission_cannot_be_read_or_claimed(settlement_job,change):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        admission=successor.settlement_admission.model_dump(mode="json")
        if change=="future_version":
            admission["schema_version"]=2
        elif change=="hash":
            admission["asset_sha256"]="0"*64
        else:
            admission=None
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET settlement_admission=%s::jsonb WHERE task_id=%s",
                (json.dumps(admission),successor.task_id))
        before=originals(h)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.get(successor.task_id)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.begin(successor.task_id,worker_id="settler",execution_kind="settlement_only")
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.vectors.reconcile_application(successor.task_id)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_future_receipt_version_is_not_accepted_as_historical_settlement(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        successor=await h.jobs.ensure_settlement(h.payload["task_id"])
        await EmbeddingTaskHandler(forbidden_service(),h.jobs,worker_id="settler")(
            QueuedTask("2-0",await successor_payload(h,successor.task_id)))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET settlement_receipt=jsonb_set(settlement_receipt,'{{schema_version}}','2') WHERE task_id=%s",
                (successor.task_id,))
        before=originals(h)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.jobs.get(successor.task_id)
        with pytest.raises(ValueError,match="settlement evidence"):
            await h.vectors.reconcile_application(successor.task_id)
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
async def test_old_columns_remain_readonly_and_admission_cannot_initialize_or_partially_commit(settlement_job):
    h=settlement_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await interrupted_completion(h,endpoint)
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            for column in ("execution_kind","settlement_admission","settlement_receipt"):
                cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN {column}")
        before=originals(h)
        job=await h.jobs.get(h.payload["task_id"])
        assert job.execution_kind=="embedding" and job.settlement_admission is None
        assert (await h.vectors.reconcile_application(job.task_id)).status=="applied"
        with pytest.raises(Exception,match="execution_kind"):
            await h.jobs.ensure_settlement(job.task_id)
        assert originals(h)==before and len(endpoint.requests)==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS total FROM {h.settings.database.postgres_task_outbox_table}")
            assert cur.fetchone()["total"]==1


@pytest.mark.asyncio
async def test_independent_cli_missing_stores_stays_readonly_and_errors_remain_private(settlement_job):
    h=settlement_job
    settings=h.settings.model_copy(deep=True)
    names=[]
    for field in ("postgres_embedding_job_table","postgres_test_case_table","postgres_test_case_version_table",
        "postgres_test_case_embedding_table","postgres_task_outbox_table"):
        name="case_observe_absent_"+uuid4().hex[:12]
        setattr(settings.database,field,name)
        names.append(name)
    environment=cli_environment(SimpleNamespace(settings=settings))
    environment["DATABASE__POSTGRES_TASK_OUTBOX_TABLE"]=settings.database.postgres_task_outbox_table
    command=[sys.executable,"-m","src.cli.recover_case_embedding_completion","--task-id","missing-exact-task"]
    before=originals(h)
    preview=await asyncio.to_thread(subprocess.run,command,env=environment,capture_output=True,text=True,encoding="utf-8",timeout=30)
    assert preview.returncode==0,(preview.stdout,preview.stderr)
    assert json.loads(preview.stdout)["observation"]["reason_code"]=="job_store_missing"
    executed=await asyncio.to_thread(subprocess.run,command+["--execute"],env=environment,capture_output=True,
        text=True,encoding="utf-8",timeout=30)
    assert executed.returncode==1 and not executed.stdout
    assert "case_embedding_settlement_admission_failed error_type=" in executed.stderr
    for private in ("Traceback","password","redis://","postgresql://",*names):
        assert private not in preview.stdout+preview.stderr+executed.stdout+executed.stderr
    with postgres_connect(settings) as conn,conn.cursor() as cur:
        for name in names:
            cur.execute("SELECT to_regclass(%s) AS relation",(name,))
            assert cur.fetchone()["relation"] is None
    assert originals(h)==before
