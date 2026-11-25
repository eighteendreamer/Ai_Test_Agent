"""Job completion requires original facts, not merely a progress label."""
from __future__ import annotations

from dataclasses import replace
import json
import asyncio
import threading
import multiprocessing
import os
import subprocess
import sys
from uuid import uuid4

import pytest

from tests.test_case_embedding_replica import case_replica, replica_handler
from tests.test_case_embedding_application import case_vector_job, handler, prepared_application
from tests.test_embedding_job_recovery import embedding_job, row, expire
from tests.test_embedding_sdk_attempts import embedding_endpoint
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask, RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.redis_task_worker import RedisTaskWorker
from src.schemas.case_embedding_operation import CaseEmbeddingOperation
from src.schemas.framework_approval import approval_value_hash
from tests.test_case_embedding_reconciliation import originals, cli_environment
from src.core.config import Settings
from src.schemas.model_config import ModelConfigRecord
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT


@pytest.mark.asyncio
async def test_progress_label_without_applied_vector_cannot_complete(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        assert await h.jobs.progress(execution.claim.task_id, worker_id=execution.claim.worker_id,
            expected_attempt=execution.claim.attempts, status="persisted", embedding_version=record.embedding_version,
            embedding_dimension=record.embedding_dimension)
        before = row(h)
        with pytest.raises(ValueError, match="application"):
            await h.jobs.complete(execution.claim.task_id, worker_id=execution.claim.worker_id,
                expected_attempt=execution.claim.attempts, status="completed", embedding_version=record.embedding_version,
                embedding_dimension=record.embedding_dimension, redis_key=None)
        assert row(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_normal_worker_cannot_complete_a_writer_that_returned_without_application(case_vector_job, monkeypatch):
    h = case_vector_job
    async def missing_write(*args, **kwargs):
        return 1
    monkeypatch.setattr(h.vectors, "upsert", missing_write)
    with embedding_endpoint("openai", outcome=200) as endpoint:
        with pytest.raises(ValueError, match="application"):
            await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "recovery_required" and job.recovery_phase == "persisted"
        assert job.completed_at is None and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_original_completion_scope_is_frozen_before_provider_and_terminal_receipt_is_atomic(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint)
        embed = worker._service._embedding.embed_texts
        observed = []
        async def inspect(*args, **kwargs):
            original = row(h)
            assert original.get("completion_intent") is not None, "completion scope is absent before provider send"
            assert original["completion_intent"]["replica_required"] is True
            observed.append(original["completion_intent"])
            return await embed(*args, **kwargs)
        monkeypatch.setattr(worker._service._embedding, "embed_texts", inspect)
        await worker(QueuedTask("1-0", h.payload))
        final = row(h)
        assert final["status"] == "completed" and final.get("completion_receipt") is not None
        assert final["completion_intent"] == observed[0]
        assert final["completion_receipt"]["status"] == "completed" and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_declared_replica_cannot_be_omitted_at_completion(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint)
        complete = worker._jobs.complete
        async def remove_evidence(*args, **kwargs):
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {h.jobs._table} SET vector_replica=NULL")
            return await complete(*args, **kwargs)
        monkeypatch.setattr(worker._jobs, "complete", remove_evidence)
        with pytest.raises(ValueError, match="replica"):
            await worker(QueuedTask("1-0", h.payload))
        assert row(h)["status"] == "recovery_required" and row(h)["completed_at"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [{"embedding_version": "different"}, {"embedding_dimension": 3}, {"redis_key": "different"}])
async def test_completion_outcome_must_match_original_application(case_replica, monkeypatch, change):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint)
        execute = worker._service.index_active_version
        async def drifted(**kwargs):
            return replace(await execute(**kwargs), **change)
        monkeypatch.setattr(worker._service, "index_active_version", drifted)
        with pytest.raises(ValueError, match="completion"):
            await worker(QueuedTask("1-0", h.payload))
        assert row(h)["status"] == "recovery_required" and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("replica_required", [False, True])
async def test_proven_current_attempt_finishes_once_and_terminal_cannot_be_reclaimed(case_replica, replica_required):
    h = case_replica
    old = await h.jobs.begin(h.payload["task_id"], worker_id="same-worker")
    expire(h)
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint) if replica_required else handler(h, endpoint)
        worker._worker_id = "same-worker"
        await worker(QueuedTask("1-0", h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "completed" and job.attempts == 2
        assert job.completion_intent.replica_required is replica_required
        assert job.completion_receipt.execution_attempt == 2 and job.completion_receipt.worker_id == "same-worker"
        assert job.completion_receipt.intent_sha256 == approval_value_hash(row(h)["completion_intent"])
        before = originals(h)
        assert await h.jobs.begin(job.task_id, worker_id="same-worker") is None
        assert not await h.jobs.complete(job.task_id, worker_id=old.worker_id, expected_attempt=old.attempts,
            status="completed", embedding_version=job.embedding_version, embedding_dimension=job.embedding_dimension,
            redis_key=job.redis_key)
        await worker(QueuedTask("2-0", h.payload))
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_terminal_receipt_is_observed_without_redis_or_mutation(case_replica):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await replica_handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.completion_intent_recorded and report.completion_recorded
        assert report.completion_status == "completed" and report.completion_replica_required is True
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_replica_proof_does_not_grant_a_dead_owner_completion(case_replica):
    from src.application.test_cases.embedding_replica_service import CaseEmbeddingReplicaService
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        expire(h)
        assert await h.jobs.begin(h.payload["task_id"], worker_id="reconciler") is None
        await CaseEmbeddingReplicaService(h.vectors, h.redis).repair(h.payload["task_id"])
        before = originals(h)
        assert not await h.jobs.complete(execution.claim.task_id, worker_id=execution.claim.worker_id,
            expected_attempt=execution.claim.attempts, status="completed", embedding_version=record.embedding_version,
            embedding_dimension=record.embedding_dimension, redis_key=None)
        assert originals(h) == before and row(h)["status"] == "recovery_required"
        assert row(h)["completion_receipt"] is None and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_completion_scope_cannot_be_changed_after_provider_send(case_replica, monkeypatch):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h, endpoint)
        complete = worker._jobs.complete
        async def downgrade_scope(*args, **kwargs):
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {h.jobs._table} SET completion_intent=jsonb_set(completion_intent,'{{replica_required}}','false')")
            return await complete(*args, **kwargs)
        monkeypatch.setattr(worker._jobs, "complete", downgrade_scope)
        with pytest.raises(ValueError, match="provider evidence"):
            await worker(QueuedTask("1-0", h.payload))
        assert row(h)["status"] == "recovery_required" and row(h)["completion_receipt"] is None
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["schema", "source", "application", "attempt", "outcome", "worker", "time", "owner", "superseded_scope"])
async def test_bad_completion_receipt_is_refused_by_both_readers(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        path, value = {"schema": ("schema_version", True), "source": ("source_sha256", "0" * 64),
            "application": ("application_sha256", "0" * 64), "attempt": ("execution_attempt", 2),
            "outcome": ("embedding_dimension", 3), "worker": ("worker_id", "different-worker"),
            "time": ("recorded_at", "2025-01-01T00:00:00Z"), "owner": ("status", "completed"),
            "superseded_scope": ("status", "superseded")}[change]
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET completion_receipt=jsonb_set(completion_receipt,%s,%s::jsonb)",
                ("{" + path + "}", json.dumps(value)))
            if change == "owner":
                cur.execute(f"UPDATE {h.jobs._table} SET worker_id='new-owner'")
            elif change == "superseded_scope":
                cur.execute(f"UPDATE {h.jobs._table} SET status='superseded'")
        before = originals(h)
        with pytest.raises(ValueError, match="completion receipt"):
            await h.jobs.get(h.payload["task_id"])
        with pytest.raises(ValueError, match="completion receipt"):
            await h.vectors.reconcile_application(h.payload["task_id"])
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("drop_columns", [False, True])
async def test_legacy_provider_canonical_facts_stay_readable_without_inventing_completion(case_vector_job, drop_columns):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        raw = row(h)
        # Exact version-1 shape from the pre-scope writer, not an old deployment incident.
        legacy = {k:v for k,v in raw["provider_operation"].items() if k != "completion_intent_sha256"}
        legacy["schema_version"] = 1
        decoded = CaseEmbeddingOperation.model_validate(legacy)
        assert decoded.model_dump(mode="json") == legacy
        proof = {**raw["vector_application"], "operation_sha256": approval_value_hash(legacy)}
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"""UPDATE {h.jobs._table} SET provider_operation=%s::jsonb,vector_application=%s::jsonb,
                completion_intent=NULL,status='persisted'""", (json.dumps(legacy),json.dumps(proof)))
            if drop_columns:
                cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN completion_intent,DROP COLUMN completion_receipt")
        before = originals(h)
        observed = await h.jobs.get(h.payload["task_id"])
        assert observed.provider_operation.schema_version == 1 and observed.completion_intent is None
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status == "applied" and not report.completion_intent_recorded and not report.completion_recorded
        assert report.completion_replica_required is None
        with pytest.raises(ValueError, match="frozen scope"):
            await h.jobs.complete(execution.claim.task_id, worker_id=execution.claim.worker_id,
                expected_attempt=execution.claim.attempts,status="completed",embedding_version=record.embedding_version,
                embedding_dimension=record.embedding_dimension,redis_key=None)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["completed_source", "superseded_source"])
async def test_terminal_update_cannot_commit_a_source_changed_by_its_own_trigger(case_vector_job, change):
    h = case_vector_job
    function = "case_apply_completion_" + uuid4().hex[:12]
    trigger = function + "_trigger"
    if change == "superseded_source":
        mutation = f"UPDATE {h.vectors._case_table} SET active_version_id=NEW.case_version_id::uuid,record=jsonb_set(record,'{{active_version_id}}',to_jsonb(NEW.case_version_id));"
    else:
        mutation = f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}',to_jsonb('changed-during-completion'::text));"
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "superseded_source":
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
            cur.execute(f"""CREATE FUNCTION {function}() RETURNS TRIGGER LANGUAGE plpgsql AS $$
                BEGIN IF NEW.completion_receipt IS NOT NULL THEN {mutation} END IF; RETURN NEW; END $$""")
            cur.execute(f"CREATE TRIGGER {trigger} AFTER UPDATE ON {h.jobs._table} FOR EACH ROW EXECUTE FUNCTION {function}()")
        with embedding_endpoint("openai", outcome=200) as endpoint:
            with pytest.raises(ValueError, match="source|superseded"):
                await handler(h, endpoint)(QueuedTask("1-0", h.payload))
            current = row(h)
            assert current["completion_receipt"] is None and current["completed_at"] is None
            assert current["status"] == ("recovery_required" if change == "completed_source" else "retryable")
            assert len(endpoint.requests) == (1 if change == "completed_source" else 0)
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS {trigger} ON {h.jobs._table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


@pytest.mark.asyncio
async def test_completion_commit_ack_loss_and_duplicate_delivery_preserve_terminal(case_replica, monkeypatch, caplog):
    h = case_replica
    with embedding_endpoint("openai", outcome=200) as endpoint:
        worker = replica_handler(h,endpoint)
        complete = worker._jobs._complete_sync
        def lost_ack(*args,**kwargs):
            assert complete(*args,**kwargs)
            raise ConnectionError("private completion commit ACK body")
        monkeypatch.setattr(worker._jobs,"_complete_sync",lost_ack)
        caplog.set_level("INFO")
        with pytest.raises(ConnectionError):
            await worker(QueuedTask("1-0",h.payload))
        job = await h.jobs.get(h.payload["task_id"])
        assert job.status == "completed" and job.completion_receipt is not None
        before = originals(h)
        await replica_handler(h,endpoint)(QueuedTask("2-0",h.payload))
        assert originals(h) == before and len(endpoint.requests)==1
        result = await asyncio.to_thread(subprocess.run,[sys.executable,"-m","src.cli.reconcile_case_embedding",
            "--task-id",job.task_id],env=cli_environment(h),capture_output=True,text=True,encoding="utf-8",timeout=30)
        assert result.returncode==0,(result.stdout,result.stderr)
        report=json.loads(result.stdout)
        assert report["completion_recorded"] and report["completion_status"]=="completed"
        record=next(r for r in caplog.records if r.message=="case_embedding_completion_unconfirmed")
        ContextFilter().filter(record)
        output=ContextFormatter(LOG_FORMAT).format(record)+result.stdout+result.stderr
        assert job.task_id in output and "ConnectionError" in output
        for private in ("Valid login","must-not-leak","private completion commit ACK body","vectors","invocation_id"):
            assert private not in output


@pytest.mark.asyncio
async def test_receipt_sql_failure_rolls_back_terminal_and_preserves_recovery_state(case_vector_job):
    h=case_vector_job
    function="case_apply_completion_"+uuid4().hex[:12]
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"""CREATE FUNCTION {function}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN
                IF NEW.completion_receipt IS NOT NULL THEN RAISE EXCEPTION 'controlled completion receipt failure'; END IF;
                RETURN NEW; END $$""")
            cur.execute(f"CREATE TRIGGER reject_completion BEFORE UPDATE ON {h.jobs._table} FOR EACH ROW EXECUTE FUNCTION {function}()")
        with embedding_endpoint("openai",outcome=200) as endpoint:
            with pytest.raises(Exception,match="controlled completion receipt failure"):
                await handler(h,endpoint)(QueuedTask("1-0",h.payload))
            job=await h.jobs.get(h.payload["task_id"])
            assert job.status=="recovery_required" and job.completion_receipt is None and job.completed_at is None
            assert job.vector_application is not None and len(endpoint.requests)==1
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS reject_completion ON {h.jobs._table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


def completion_producer(settings_data,config_data,payload,window,entered,trace,queue_options=None):
    async def run():
        settings=Settings.model_validate(settings_data)
        h=type("Harness",(),{"settings":settings})()
        h.vectors=PostgresTestCaseEmbeddingStore(settings)
        endpoint=type("Endpoint",(),{"config":ModelConfigRecord.model_validate(config_data)})()
        worker=handler(h,endpoint)
        complete=worker._jobs._complete_sync
        def paused(*args,**kwargs):
            trace.put("completion_entered")
            if window=="committed":
                assert complete(*args,**kwargs)
                trace.put("completion_committed")
            entered.set()
            threading.Event().wait()
        worker._jobs._complete_sync=paused
        if queue_options is None:
            await worker(QueuedTask("1-0",payload))
        else:
            queue=RedisTaskQueue(settings.database.redis_url,stream=queue_options["stream"],
                group=queue_options["group"],retention_seconds=0)
            await queue.connect()
            try:
                consumer=RedisTaskWorker(queue,consumer=queue_options["consumer"],handler=worker,
                    block_ms=0,reclaim_idle_ms=100,retry_base_ms=10,retry_max_ms=10,
                    task_timeout_seconds=30)
                await consumer.run_once()
            finally:
                await queue.close()
    trace.put("producer_started")
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window",["before_update","committed"])
async def test_independent_completion_producer_kill_cannot_replay_or_rewrite_original(case_vector_job,window,request):
    import queue
    h=case_vector_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        ctx=multiprocessing.get_context("spawn")
        entered,trace=ctx.Event(),ctx.Queue()
        process=ctx.Process(target=completion_producer,args=(h.settings.model_dump(mode="json"),
            endpoint.config.model_dump(mode="json"),h.payload,window,entered,trace))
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
            assert reached,f"completion producer missed {window}; exit={process.exitcode}; trace={events}"
            original=row(h)
            assert original["status"]==("completed" if window=="committed" else "persisted")
            assert (original["completion_receipt"] is not None)==(window=="committed")
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join,10)
            trace.close()
        assert not process.is_alive() and process.exitcode!=0
        if window=="before_update":
            expire(h)
        before=originals(h)
        await handler(h,endpoint)(QueuedTask("2-0",h.payload))
        after=originals(h)
        if window=="committed":
            assert after==before
        else:
            current=row(h)
            assert current["status"]=="recovery_required" and current["recovery_phase"]=="persisted"
            assert current["completion_receipt"] is None
            assert {k:v for k,v in current.items() if k not in {"status","recovery_phase","worker_id","lease_expires_at","updated_at"}}=={
                k:v for k,v in before[h.jobs._table][0]["record"].items() if k not in {"status","recovery_phase","worker_id","lease_expires_at","updated_at"}}
        assert len(endpoint.requests)==1


@pytest.mark.skipif(os.getenv("RUN_LIVE_REDIS_TESTS") != "1",
    reason="requires isolated Redis Streams for independent Worker recovery")
@pytest.mark.asyncio
async def test_completed_case_embedding_ack_window_recovers_original_stream_delivery(case_vector_job):
    import queue as thread_queue

    h=case_vector_job
    suffix=uuid4().hex[:12]
    settings=h.settings.model_copy(deep=True)
    settings.database.postgres_task_outbox_table="case_complete_outbox_"+suffix
    stream="qa:test:case-complete:"+suffix
    group="case-complete-workers"
    producer="case-complete-producer"
    outbox=PostgresTaskOutbox(settings)
    delivery=RedisTaskQueue(settings.database.redis_url,stream=stream,group=group,retention_seconds=0)
    process=None
    trace=None
    try:
        await outbox.initialize()
        await delivery.connect()
        assert await outbox.enqueue(event_key="case_embedding:"+h.payload["task_id"],
            stream=stream,payload=h.payload)
        assert await outbox.relay_once(delivery,limit=1)==1

        with embedding_endpoint("openai",outcome=200) as endpoint:
            ctx=multiprocessing.get_context("spawn")
            entered,trace=ctx.Event(),ctx.Queue()
            process=ctx.Process(target=completion_producer,args=(settings.model_dump(mode="json"),
                endpoint.config.model_dump(mode="json"),h.payload,"committed",entered,trace,
                {"stream":stream,"group":group,"consumer":producer}))
            process.start()
            reached=await asyncio.to_thread(entered.wait,30)
            events=[]
            while True:
                try:
                    events.append(trace.get_nowait())
                except thread_queue.Empty:
                    break
            assert reached,f"producer did not reach committed completion: exit={process.exitcode}; trace={events}"
            pending=await delivery.pending()
            assert len(pending)==1 and pending[0]["consumer"]==producer
            committed=await h.jobs.get(h.payload["task_id"])
            assert committed.status=="completed" and committed.completion_receipt is not None
            assert committed.attempts==1 and len(endpoint.requests)==1
            before=originals(h)

            assert process.is_alive(),"producer exited before the Redis ACK boundary was observed"
            process.kill()
            await asyncio.to_thread(process.join,10)
            assert not process.is_alive() and process.exitcode!=0

            replacement=RedisTaskWorker(delivery,consumer="case-complete-recovery",
                handler=handler(h,endpoint),block_ms=0,reclaim_idle_ms=100,retry_base_ms=10,
                retry_max_ms=10,task_timeout_seconds=30)
            deadline=asyncio.get_running_loop().time()+5
            acknowledged=0
            while acknowledged==0 and asyncio.get_running_loop().time()<deadline:
                acknowledged+=await replacement.run_once()
                if acknowledged==0:
                    await asyncio.sleep(0.02)
            assert acknowledged==1,"replacement Worker did not ACK the original pending delivery"
            assert await delivery.pending()==[]
            assert await delivery._client.xlen(stream)==1
            assert originals(h)==before
            final=await h.jobs.get(h.payload["task_id"])
            assert final.status=="completed" and final.attempts==1
            assert final.completion_receipt==committed.completion_receipt
            assert len(endpoint.requests)==1,"terminal recovery resent the physical embedding request"
    finally:
        if process is not None and process.is_alive():
            process.kill()
            await asyncio.to_thread(process.join,10)
        if trace is not None:
            trace.close()
            trace.join_thread()
        if delivery._client is not None:
            await delivery._client.delete(stream,stream+":dead_letter")
            assert not await delivery._client.exists(stream,stream+":dead_letter")
        await delivery.close()
        with postgres_connect(settings) as conn,conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {settings.database.postgres_task_outbox_table}")
            cur.execute("SELECT to_regclass(%s) AS relation",
                (settings.database.postgres_task_outbox_table,))
            assert cur.fetchone()["relation"] is None


@pytest.mark.asyncio
async def test_actual_cancel_after_completion_commit_reports_unconfirmed_but_does_not_undo(case_vector_job,monkeypatch,caplog):
    h=case_vector_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        worker=handler(h,endpoint)
        complete=worker._jobs._complete_sync
        entered,release,finished=threading.Event(),threading.Event(),threading.Event()
        def committed_then_wait(*args,**kwargs):
            try:
                assert complete(*args,**kwargs)
                entered.set()
                assert release.wait(15),"completion waiter was not released"
                return True
            finally:
                finished.set()
        monkeypatch.setattr(worker._jobs,"_complete_sync",committed_then_wait)
        caplog.set_level("INFO")
        pending=asyncio.create_task(worker(QueuedTask("1-0",h.payload)))
        try:
            assert await asyncio.to_thread(entered.wait,15)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        finally:
            release.set()
            await asyncio.gather(pending,return_exceptions=True)
            assert await asyncio.to_thread(finished.wait,5)
        job=await h.jobs.get(h.payload["task_id"])
        assert job.status=="completed" and job.completion_receipt is not None
        before=originals(h)
        await handler(h,endpoint)(QueuedTask("2-0",h.payload))
        assert originals(h)==before and len(endpoint.requests)==1
        record=next(r for r in caplog.records if r.message=="case_embedding_completion_unconfirmed")
        assert record.error_type=="CancelledError" and record.task_id==job.task_id


@pytest.mark.asyncio
async def test_application_capability_neither_consumes_nor_repairs_completion_authority(case_vector_job):
    h=case_vector_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await handler(h,endpoint)(QueuedTask("1-0",h.payload))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET completion_receipt=jsonb_set(completion_receipt,'{{source_sha256}}',%s::jsonb)",
                (json.dumps("0"*64),))
        before=originals(h)
        with pytest.raises(ValueError,match="completion receipt"):
            await h.jobs.get(h.payload["task_id"])
        capability=await h.vectors._saved_application(h.payload["task_id"])
        assert not hasattr(capability,"embed") and not hasattr(capability.claim,"completion_receipt")
        assert await h.vectors.apply_saved_response(h.payload["task_id"])==0
        with pytest.raises(ValueError,match="completion receipt"):
            await h.vectors.reconcile_application(h.payload["task_id"])
        assert originals(h)==before and len(endpoint.requests)==1


@pytest.mark.asyncio
@pytest.mark.parametrize("change",["proof_target","row_rehash"])
async def test_application_drift_and_unproven_completion_are_both_visible(case_vector_job,change):
    h=case_vector_job
    with embedding_endpoint("openai",outcome=200) as endpoint:
        await handler(h,endpoint)(QueuedTask("1-0",h.payload))
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            if change=="proof_target":
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{vector_table}}','\"other_table\"')")
            else:
                cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
                cur.execute(f"SELECT to_jsonb(r) AS record FROM {h.vectors._table} r")
                digest=approval_value_hash(cur.fetchone()["record"])
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{row_sha256}}',%s::jsonb)",
                    (json.dumps(digest),))
        before=originals(h)
        report=await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status=="drifted" and not report.physical_row_verified
        assert report.reason_code==("application_target_changed" if change=="proof_target" else "applied_row_mismatches_response")
        assert report.completion_recorded and report.completion_status is None
        assert report.completion_evidence_status=="unproven_application" and report.automatic_replay_allowed is False
        with pytest.raises(ValueError,match="completion receipt"):
            await h.jobs.get(h.payload["task_id"])
        assert originals(h)==before and len(endpoint.requests)==1
