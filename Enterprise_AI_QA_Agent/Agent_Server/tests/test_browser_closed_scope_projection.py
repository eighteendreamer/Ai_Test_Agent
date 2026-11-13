"""Closed native scope plus original process absence can finish cleanup."""
import json
from datetime import datetime,timezone
from uuid import uuid4

import pytest
from psycopg import sql
from sqlalchemy.exc import DBAPIError

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_store import PostgresRecordingStore
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.schemas.framework_approval import approval_value_hash
from src.runtime.task_deferred import TaskDeferred
from src.schemas.recording import RecordingDriverKind,RecordingSession,RecordingStatus
from test_browser_cleanup_query import browser_inventory,close_helper

pytest_plugins=("test_browser_cleanup_query",)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_resource_exists",[True,False])
@pytest.mark.parametrize("receipt_status",["running","failed"])
async def test_closed_scope_completes_original_cleanup_after_projection_repair(
        browser_inventory,session_resource_exists,receipt_status):
    h=browser_inventory
    recording_store=PostgresRecordingStore(h.settings)
    await recording_store.initialize()
    recording=await recording_store.create_session(RecordingSession(
        project_id="p-closed-scope-"+uuid4().hex,entry_url="about:blank",
        driver_kind=RecordingDriverKind.playwright_managed,status=RecordingStatus.ready,
        metadata={"browser_allocation_id":h.allocation_id}))
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT processes FROM {} WHERE allocation_id=%s").format(h.allocations._table),
            (h.allocation_id,))
        original_processes=cur.fetchone()["processes"]
        cur.execute(sql.SQL("UPDATE {} SET lease_record=lease_record || %s::jsonb WHERE allocation_id=%s").format(
            h.allocations._table),(json.dumps({"recording_id":recording.id}),h.allocation_id))
        cur.execute(sql.SQL("UPDATE {} SET processes='[]'::jsonb WHERE allocation_id=%s").format(
            h.allocations._table),(h.allocation_id,))
    allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
    descriptor={"scope_id":uuid4().hex,"method":"windows_job_at_creation",
        "owner":{"pid":1,"created_at":1.0}}
    closure={"scope_id":descriptor["scope_id"],"method":"windows_job_wait_handles_and_accounting_zero",
        "closed_at":datetime.now(timezone.utc).isoformat().replace("+00:00","Z"),
        "active_processes":0,"waited_processes":1,"spawned_roots":1}
    await h.allocations.register_process_scope(allocation,descriptor)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes=%s::jsonb WHERE allocation_id=%s").format(
            h.allocations._table),(json.dumps(original_processes),h.allocation_id))
    allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
    await h.allocations.close_process_scope(allocation,descriptor,closure)
    await close_helper(h)
    if not session_resource_exists:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE session_id=%s AND resource_key=%s AND metadata->>'allocation_id'=%s").format(
                sql.Identifier(h.settings.database.postgres_session_resource_table)),
                (h.lease.session_id,h.lease.resource_id,h.allocation_id))
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup",namespace=h.prefix)
    if receipt_status=="failed":
        await h.store.finish(task_id,worker_id="source-cleanup",status="failed",error_type="ConnectionError",lease=h.lease)
    receipt_before=h.store._read_sync(task_id)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    def forbidden_cleanup(*args,**kwargs):
        raise AssertionError("closed-scope settlement must not redispatch process cleanup")
    callback._cleanup_sync=forbidden_cleanup
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    await handler(h.task)
    # Settlement is authorized only by the closed-scope and original-set proof.
    session_resources=await h.sessions.list(h.lease.session_id,active_only=False)
    if session_resource_exists:
        assert len(session_resources)==1 and session_resources[0].status.value=="released"
    else:
        assert session_resources==[]
    assert (await recording_store.get_session(recording.id)).status==RecordingStatus.failed
    assert (await recording_store.get_session(recording.id)).finalize_metrics["failure_reason"]=="browser_resource_recovered"
    assert (await h.manager.usage_snapshot()).get("global:all",0)==0
    report=await h.store.reconcile(task_id,h.lease,namespace=h.prefix)
    if receipt_status=="running":
        assert report.status=="completed" and report.attempts==1
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT status,record->'result_commit' AS result_commit FROM {} WHERE task_id=%s").format(
                h.store._table),(task_id,))
            receipt=cur.fetchone()
        assert receipt["status"]=="completed"
        assert receipt["result_commit"]["method"]=="browser_native_scope_absence"
    else:
        assert report.status=="observed_absent" and report.attempts==1
        assert h.store._read_sync(task_id)==receipt_before
    await recording_store.delete_session(recording.id)


@pytest.mark.asyncio
@pytest.mark.parametrize("scope_state",["missing","open"])
async def test_process_absence_without_closed_native_scope_keeps_receipt_and_quota_unknown(
        browser_inventory,scope_state):
    h=browser_inventory
    await close_helper(h)
    if scope_state=="open":
        allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET processes='[]'::jsonb WHERE allocation_id=%s").format(
                h.allocations._table),(h.allocation_id,))
        allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
        await h.allocations.register_process_scope(allocation,{"scope_id":uuid4().hex,
            "method":"windows_job_at_creation","owner":{"pid":1,"created_at":1.0}})
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET processes=%s::jsonb WHERE allocation_id=%s").format(
                h.allocations._table),(json.dumps([{"pid":h.process.pid,"created_at":h.created_at}]),h.allocation_id))
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup",namespace=h.prefix)
    before=h.store._read_sync(task_id)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    with pytest.raises(TaskDeferred,match="cleanup receipt"):
        await handler(h.task)
    assert h.store._read_sync(task_id)==before
    assert (await h.manager.usage_snapshot())["global:all"]==1
    report=await h.store.reconcile(task_id,h.lease,namespace=h.prefix)
    assert report.status=="unknown" and report.attempts==1


@pytest.mark.asyncio
async def test_projection_commit_before_receipt_failure_redelivers_without_external_cleanup(browser_inventory):
    h=browser_inventory
    await close_helper(h)
    allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
    process_records=allocation["processes"]
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes='[]'::jsonb WHERE allocation_id=%s").format(
            h.allocations._table),(h.allocation_id,))
    allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
    descriptor={"scope_id":uuid4().hex,"method":"windows_job_at_creation",
        "owner":{"pid":1,"created_at":1.0}}
    closure={"scope_id":descriptor["scope_id"],"method":"windows_job_wait_handles_and_accounting_zero",
        "closed_at":datetime.now(timezone.utc).isoformat().replace("+00:00","Z"),
        "active_processes":0,"waited_processes":1,"spawned_roots":1}
    await h.allocations.register_process_scope(allocation,descriptor)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET processes=%s::jsonb WHERE allocation_id=%s").format(
            h.allocations._table),(json.dumps(process_records),h.allocation_id))
    allocation=(await h.allocations.get_many([h.allocation_id],namespace=h.prefix))[h.allocation_id]
    await h.allocations.close_process_scope(allocation,descriptor,closure)
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source-cleanup",namespace=h.prefix)
    receipt_before=h.store._read_sync(task_id)
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    function="browser_completion_block_"+uuid4().hex[:12]
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.status='completed' AND NEW.record ? 'absence_observation' THEN "
                "RAISE EXCEPTION 'controlled cleanup receipt commit failure'; END IF; RETURN NEW; END $$").format(
                    sql.Identifier(function)))
            cur.execute(sql.SQL("CREATE TRIGGER block_browser_completion BEFORE UPDATE ON {} "
                "FOR EACH ROW EXECUTE FUNCTION {}()").format(h.store._table,sql.Identifier(function)))
        with pytest.raises(DBAPIError,match="controlled cleanup receipt commit failure"):
            await handler(h.task)
        assert h.store._read_sync(task_id)==receipt_before
        assert (await h.manager.usage_snapshot())["global:all"]==1
        assert (await h.sessions.list(h.lease.session_id,active_only=False))[0].status.value=="released"
        queries=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
        assert len(queries)==1 and queries[0]["result"]["status"]=="absent"
        query_digest=approval_value_hash({key:queries[0][key] for key in ("query_id","request","result")})
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER block_browser_completion ON {}").format(h.store._table))
            cur.execute(sql.SQL("DROP FUNCTION {}()").format(sql.Identifier(function)))
        await handler(h.task)
        assert (await h.manager.usage_snapshot()).get("global:all",0)==0
        receipt=h.store._read_sync(task_id)
        assert receipt["status"]=="completed" and receipt["attempts"]==1
        assert receipt["record"]["result_commit"]["method"]=="browser_native_scope_absence"
        queries=await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
        assert len(queries)==2 and all(row["result"]["status"]=="absent" for row in queries)
        assert approval_value_hash({key:queries[0][key] for key in ("query_id","request","result")})==query_digest
        assert (await h.sessions.list(h.lease.session_id,active_only=False))[0].status.value=="released"
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS block_browser_completion ON {}").format(h.store._table))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))
