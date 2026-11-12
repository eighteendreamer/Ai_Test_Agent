"""Proof removal must not turn a new receipt into unproved legacy authority."""
import json

import pytest
from psycopg import sql

from test_browser_cleanup_query import browser_query,browser_inventory,originals
from test_resource_cleanup_worker import expired_lease
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_resource_cleanup_store import reconcile_cleanup_receipt
from uuid import uuid4
from src.schemas.resource_cleanup_receipt import cleanup_snapshot,cleanup_result_commit,CleanupResultCommit
from src.schemas.browser_cleanup_query import BrowserCleanupTargetQueryRequest
from src.schemas.resource_cleanup import DockerResourceAbsenceObservation
from dataclasses import replace
from datetime import datetime,timezone


@pytest.mark.parametrize("record",[None,[],"broken-record"])
def test_malformed_cleanup_receipt_is_drifted_without_swallowing_reader_errors(record):
    lease=expired_lease("docker","invalid-record","a"*64)
    result=reconcile_cleanup_receipt("invalid-record",lease,{"task_id":"invalid-record","record":record,
        "status":"completed","worker_id":"cleanup","attempts":1})
    assert result.status=="drifted" and result.terminal_status is None


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer",["history","claim","completed","readonly"])
async def test_new_terminal_receipt_cannot_downgrade_by_removing_result_commit(browser_inventory,consumer):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source",namespace=h.prefix)
    await h.store.begin_target_query(task_id,h.lease,namespace=h.prefix,observer_worker_id="observer")
    await h.store.finish(task_id,worker_id="source",status="completed",lease=h.lease)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET record=record-'result_commit' WHERE task_id=%s").format(h.store._table),(task_id,))
    before=originals(h)
    if consumer=="readonly":
        assert (await h.store.reconcile(task_id,h.lease,namespace=h.prefix)).status=="drifted"
    else:
        with pytest.raises(ValueError,match="receipt|commit"):
            if consumer=="history": await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix)
            elif consumer=="claim": await h.store.begin("alias",h.lease,worker_id="replacement",namespace=h.prefix)
            else: await h.store.completed(task_id,allocation_id=h.allocation_id)
    assert originals(h)==before and h.process.poll() is None
    assert (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation",["proof","remove","format","source"])
async def test_result_commit_sql_postimage_drift_rolls_back_to_running(browser_inventory,mutation):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source",namespace=h.prefix)
    before=originals(h)
    function="browser_query_fn_"+uuid4().hex[:12]
    change={"proof":"NEW.record=jsonb_set(NEW.record,'{result_commit,receipt_sha256}','\""+"0"*64+"\"');",
        "remove":"NEW.record=NEW.record-'result_commit';",
        "format":"NEW.record=jsonb_set(NEW.record,'{receipt_schema_version}','1');",
        "source":"NEW.record=jsonb_set(NEW.record,'{result_commit,original_receipt,worker_id}','\"forged\"');"}[mutation]
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN "
                "IF NEW.record ? 'result_commit' AND NOT (OLD.record ? 'result_commit') THEN {} END IF; RETURN NEW; END $$").format(
                    sql.Identifier(function),sql.SQL(change)))
            cur.execute(sql.SQL("CREATE TRIGGER drift_result BEFORE UPDATE ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                h.store._table,sql.Identifier(function)))
        with pytest.raises(ValueError,match="receipt|commit"):
            await h.store.finish(task_id,worker_id="source",status="completed",lease=h.lease)
        assert originals(h)==before and h.process.poll() is None
        assert (await h.manager.usage_snapshot())["global:all"]==1
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS drift_result ON {}").format(h.store._table))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))


@pytest.mark.asyncio
@pytest.mark.parametrize("version",[1,True,"2",None])
async def test_receipt_format_downgrade_or_malformed_version_is_not_completion(browser_inventory,version):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source",namespace=h.prefix)
    await h.store.finish(task_id,worker_id="source",status="completed",lease=h.lease)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET record=jsonb_set(record,'{{receipt_schema_version}}',%s::jsonb) WHERE task_id=%s").format(
            h.store._table),(json.dumps(version),task_id))
    before=originals(h)
    assert (await h.store.reconcile(task_id,h.lease,namespace=h.prefix)).status=="drifted"
    with pytest.raises(ValueError): await h.store.begin("alias",h.lease,worker_id="replacement",namespace=h.prefix)
    assert originals(h)==before


@pytest.mark.asyncio
@pytest.mark.parametrize("consumer",["begin_query","empty_history","absence_noop"])
@pytest.mark.parametrize("corruption",["missing","digest"])
async def test_terminal_reader_cannot_short_circuit_a_broken_result_commit(browser_inventory,consumer,corruption):
    h=browser_inventory
    lease=(replace(h.lease,resource_type="docker",resource_id="docker-proof-reader",external_resource_id="a"*64)
        if consumer=="absence_noop" else h.lease)
    task_id="terminal-proof-reader"
    await h.store.begin(task_id,lease,worker_id="source",namespace=h.prefix)
    await h.store.finish(task_id,worker_id="source",status="completed",lease=lease)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        change=sql.SQL("record-'result_commit'") if corruption=="missing" else sql.SQL(
            "jsonb_set(record,'{result_commit,receipt_sha256}',%s::jsonb)")
        params=(task_id,) if corruption=="missing" else (json.dumps("0"*64),task_id)
        cur.execute(sql.SQL("UPDATE {} SET record={} WHERE task_id=%s").format(h.store._table,change),params)
    before=originals(h)
    with pytest.raises(ValueError,match="receipt|commit|identity"):
        if consumer=="begin_query":
            await h.store.begin_target_query(task_id,lease,namespace=h.prefix,observer_worker_id="observer")
        elif consumer=="empty_history":
            await h.store.list_target_queries(task_id,lease,namespace=h.prefix)
        else:
            observation=DockerResourceAbsenceObservation(container_id=lease.external_resource_id,allocation_id=lease.allocation_id,
                lease_namespace=h.prefix,observer_worker_id="observer",observed_at=datetime.now(timezone.utc))
            await h.store.complete_observed_absence(task_id,lease,observation,namespace=h.prefix)
    assert originals(h)==before and h.process.poll() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("model",["snapshot","commit","query"])
async def test_new_receipt_validation_error_does_not_echo_private_input(browser_inventory,model):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source",namespace=h.prefix)
    original=originals(h)["receipt"][0]["record"]
    await h.store.begin_target_query(task_id,h.lease,namespace=h.prefix,observer_worker_id="observer")
    query=(await h.store.list_target_queries(task_id,h.lease,namespace=h.prefix))[0]["request"]
    private="controlled-private-validation-input"
    with pytest.raises(ValueError) as denied:
        if model=="snapshot":
            cleanup_snapshot({**original,"record":private})
        elif model=="commit":
            result={**original,"status":"completed","completed_at":original["updated_at"]}
            proof=cleanup_result_commit(original,result)
            CleanupResultCommit.model_validate_json(json.dumps({**proof,"attempts":private}))
        else:
            BrowserCleanupTargetQueryRequest.model_validate_json(json.dumps({**query,"observer_worker_id":{"private":private}}))
    assert private not in str(denied.value)


@pytest.mark.asyncio
async def test_snapshot_writer_rejects_unapproved_private_fields_before_query_persistence(browser_inventory):
    h=browser_inventory
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="source",namespace=h.prefix)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET record=record || %s::jsonb WHERE task_id=%s").format(h.store._table),
            (json.dumps({"lease_token":"controlled-private-token"}),task_id))
    before=originals(h)
    with pytest.raises(ValueError):
        await h.store.begin_target_query(task_id,h.lease,namespace=h.prefix,observer_worker_id="observer")
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT count(*) AS count FROM {}").format(h.store._queries))
        assert cur.fetchone()["count"]==0
    assert originals(h)==before
