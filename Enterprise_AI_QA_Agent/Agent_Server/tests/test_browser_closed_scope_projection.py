"""Closed native scope can repair projections, but cannot finish cleanup."""
import json
from datetime import datetime,timezone
from uuid import uuid4

import pytest
from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_store import PostgresRecordingStore
from src.runtime.browser_resource_cleanup import BrowserResourceCleanup
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.runtime.task_deferred import TaskDeferred
from src.schemas.recording import RecordingDriverKind,RecordingSession,RecordingStatus
from test_browser_cleanup_query import browser_inventory,close_helper

pytest_plugins=("test_browser_cleanup_query",)


@pytest.mark.asyncio
@pytest.mark.parametrize("session_resource_exists",[True,False])
async def test_closed_scope_repairs_session_recording_projection_without_receipt_completion(
        browser_inventory,session_resource_exists):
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
    callback=BrowserResourceCleanup(h.settings,allocations=h.allocations,namespace=h.prefix)
    handler=ResourceCleanupTaskHandler(h.store,{"browser":callback},manager=h.manager)
    with pytest.raises(TaskDeferred,match="cleanup receipt"):
        await handler(h.task)
    # Desired contract: closed native scope allows only the missing derived
    # projection. Receipt/quota remain unresolved until the normal owner path.
    session_resources=await h.sessions.list(h.lease.session_id,active_only=False)
    if session_resource_exists:
        assert len(session_resources)==1 and session_resources[0].status.value=="released"
    else:
        assert session_resources==[]
    assert (await recording_store.get_session(recording.id)).status==RecordingStatus.failed
    assert (await recording_store.get_session(recording.id)).finalize_metrics["failure_reason"]=="browser_resource_recovered"
    assert (await h.manager.usage_snapshot())["global:all"]==1
    report=await h.store.reconcile(task_id,h.lease,namespace=h.prefix)
    assert report.status=="unknown" and report.attempts==1
    await recording_store.delete_session(recording.id)
