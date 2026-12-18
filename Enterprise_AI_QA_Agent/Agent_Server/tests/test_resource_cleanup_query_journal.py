from __future__ import annotations

import asyncio
import json
import os
from dataclasses import replace
from datetime import datetime, timezone
from uuid import uuid4
from types import SimpleNamespace

import pytest
import pytest_asyncio
import multiprocessing
import threading
import queue as process_queue
from psycopg import sql

from src.application.docker_management_service import DockerCommandError
from src.core.config import get_settings
from src.core.request_context import bind_request_context
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.docker_resource_cleanup import DockerResourceCleanup
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
from src.runtime.task_deferred import TaskDeferred
from src.schemas.resource_cleanup import DockerResourceQueryObservation
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.resource_lease_manager import RedisResourceLeaseManager
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup import (DockerResourceAbsenceObservation, ResourceCleanupTargetQueryRequest,
    ResourceCleanupReconciliation)
from src.runtime.redis_task_worker import RedisTaskWorker
from src.core.config import Settings
from tests.test_resource_cleanup_worker import Manager, expired_lease, query_observation


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.environ.get("RUN_LIVE_POSTGRES_TESTS") != "1", reason="requires live PostgreSQL")]


@pytest.mark.parametrize("outcome", ["present", "failed", "unconfirmed"])
async def test_unconfirmed_target_query_preserves_durable_intent_and_result(outcome, caplog):
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-history-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-query-history", "a" * 64), allocation_id="b" * 32)
    manager = Manager()
    manager.namespace = "qa:test"
    queried = []

    class Allocations:
        async def get_many(self, ids, *, namespace):
            return {lease.allocation_id: {"allocation_id": lease.allocation_id, "lease_namespace": namespace,
                "lease_record": lease.__dict__, "container_id": lease.external_resource_id}}

    class Docker:
        async def container_exists(self, target):
            # The query request must survive a separate store/connection before
            # any external observation, not be reconstructed after the response.
            rows = await PostgresResourceCleanupStore(settings).list_target_queries(task_id, lease, namespace=manager.namespace)
            assert len(rows) == 1 and rows[0]["result"] is None
            assert rows[0]["request"]["observer_worker_id"] == "cleanup"
            assert rows[0]["request"]["lease"]["external_resource_id"] == target
            queried.append(target)
            if outcome == "failed":
                raise DockerCommandError("private-query-diagnostic")
            return True if outcome == "present" else None

        async def list_containers(self, *, cleanup_filter):
            raise AssertionError("A query must not dispatch cleanup")

    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        before = await asyncio.to_thread(store._read_sync, task_id)
        callback = DockerResourceCleanup(settings, allocations=Allocations(), namespace=manager.namespace, docker=Docker())
        with pytest.raises(TaskDeferred):
            await ResourceCleanupTaskHandler(store, {"docker": callback}, manager=manager)(QueuedTask(
                "query-0", {"task_type": "cleanup_task", "task_id": task_id, **lease.__dict__}))
        rows = await PostgresResourceCleanupStore(settings).list_target_queries(task_id, lease, namespace=manager.namespace)
        assert len(rows) == 1 and rows[0]["sequence"] > 0
        assert rows[0]["result"]["status"] == ("present" if outcome == "present" else "unknown")
        assert rows[0]["result"]["reason_code"] == {
            "present": "container_present", "failed": "query_failed", "unconfirmed": "query_unconfirmed"}[outcome]
        assert rows[0]["result"]["error_type"] == ("DockerCommandError" if outcome == "failed" else None)
        assert rows[0]["recorded_at"] is not None and queried == [lease.external_resource_id]
        assert "lease_token" not in json.dumps(rows[0]["request"])
        assert "private-query-diagnostic" not in json.dumps(rows[0]["result"]) + caplog.text
        assert await asyncio.to_thread(store._read_sync, task_id) == before
        assert manager.finalized == [] and (await store.reconcile(task_id, lease)).status == "unknown"
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


async def test_target_query_history_is_immutable_ordered_and_paginated():
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-history-pages-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-history", "a" * 64), allocation_id="b" * 32)
    kwargs = {"namespace": "qa:test", "observer_worker_id": "cleanup"}
    observation = DockerResourceQueryObservation(status="present", reason_code="container_present",
        observed_at=datetime.now(timezone.utc))
    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        before = await asyncio.to_thread(store._read_sync, task_id)
        ids = [await store.begin_target_query(task_id, lease, **kwargs) for _ in range(3)]
        await store.finish_target_query(task_id, lease, ids[0], observation, **kwargs)
        rows = await store.list_target_queries(task_id, lease, namespace="qa:test")
        assert [row["query_id"] for row in rows] == ids
        assert [row["sequence"] for row in rows] == sorted({row["sequence"] for row in rows})
        assert [row["result"] is None for row in rows] == [False, True, True]
        await store.finish_target_query(task_id, lease, ids[0], observation, **kwargs)
        assert await store.list_target_queries(task_id, lease, namespace="qa:test") == rows
        page = await store.list_target_queries(task_id, lease, namespace="qa:test", limit=1)
        assert page == rows[:1]
        assert await store.list_target_queries(task_id, lease, namespace="qa:test",
            after_sequence=page[0]["sequence"], limit=1) == rows[1:2]
        assert not await store.list_target_queries(task_id, lease, namespace="qa:test", after_sequence=rows[-1]["sequence"])
        changed = observation.model_copy(update={"observed_at": datetime.now(timezone.utc)})
        with pytest.raises(ValueError, match="immutable"):
            await store.finish_target_query(task_id, lease, ids[0], changed, **kwargs)
        assert await asyncio.to_thread(store._read_sync, task_id) == before
        with pytest.raises(ValueError, match="identity"):
            await store.list_target_queries(task_id, replace(lease, external_resource_id="c" * 64), namespace="qa:test")
        with pytest.raises(ValueError, match="identity"):
            await store.list_target_queries(task_id, lease, namespace="foreign")
        with pytest.raises(ValueError, match="identity"):
            await store.finish_target_query(task_id, lease, ids[1], observation,
                namespace="qa:test", observer_worker_id="foreign")
        with pytest.raises(ValueError, match="identity"):
            await store.finish_target_query("foreign-task", lease, ids[1], observation, **kwargs)
        for invalid in ({"limit": 0}, {"limit": True}, {"after_sequence": -1}, {"after_sequence": True}):
            with pytest.raises(ValueError, match="page"):
                await store.list_target_queries(task_id, lease, namespace="qa:test", **invalid)
        await store.finish(task_id, worker_id="original-worker", status="completed")
        terminal = await asyncio.to_thread(store._read_sync, task_id)
        assert await store.begin_target_query(task_id, lease, **kwargs) is None
        # Late evidence may be recorded but never downgrade/reclaim the receipt.
        await store.finish_target_query(task_id, lease, ids[1], observation, **kwargs)
        assert await asyncio.to_thread(store._read_sync, task_id) == terminal
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


@pytest.mark.parametrize("boundary", ["request_before_commit", "request_after_commit", "result_before_commit", "result_after_commit", "cancel_query"])
async def test_query_journal_failure_never_releases_or_dispatches_cleanup(boundary):
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-window-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-window", "a" * 64), allocation_id="b" * 32)
    manager = Manager()
    manager.namespace = "qa:test"
    queried = []

    class Observer:
        async def __call__(self, _lease):
            raise AssertionError("A journal failure must not authorize cleanup")

        async def query_target(self, value):
            queried.append(value.external_resource_id)
            if boundary == "cancel_query" and len(queried) == 1:
                raise asyncio.CancelledError()
            return query_observation(value)

    begin, finish = store.begin_target_query, store.finish_target_query
    async def fail_request(*args, **kwargs):
        if boundary == "request_after_commit":
            await begin(*args, **kwargs)
        raise ConnectionError("private-request-commit-error")
    async def fail_result(*args, **kwargs):
        if boundary == "result_after_commit":
            await finish(*args, **kwargs)
        raise ConnectionError("private-result-commit-error")
    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        before = await asyncio.to_thread(store._read_sync, task_id)
        if boundary.startswith("request_"):
            store.begin_target_query = fail_request
        elif boundary.startswith("result_"):
            store.finish_target_query = fail_result
        handler = ResourceCleanupTaskHandler(store, {"docker": Observer()}, manager=manager)
        task = QueuedTask("window-0", {"task_type": "cleanup_task", "task_id": task_id, **lease.__dict__})
        with pytest.raises(asyncio.CancelledError if boundary == "cancel_query" else ConnectionError):
            await handler(task)
        assert queried == ([] if boundary.startswith("request_") else [lease.external_resource_id])
        first = await store.list_target_queries(task_id, lease, namespace="qa:test")
        assert len(first) == (0 if boundary == "request_before_commit" else 1)
        if first:
            assert (first[0]["result"] is not None) == (boundary == "result_after_commit")
        assert await asyncio.to_thread(store._read_sync, task_id) == before and manager.finalized == []
        store.begin_target_query, store.finish_target_query = begin, finish
        await handler(task)
        rows = await store.list_target_queries(task_id, lease, namespace="qa:test")
        assert rows[:len(first)] == first and len(rows) == len(first) + 1
        assert rows[-1]["result"]["status"] == "absent"
        receipt = await asyncio.to_thread(store._read_sync, task_id)
        assert receipt["status"] == "completed" and receipt["attempts"] == 1
        assert receipt["worker_id"] == "original-worker" and manager.finalized == [lease.resource_id]
        await handler(task)
        assert await store.list_target_queries(task_id, lease, namespace="qa:test") == rows
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


@pytest.mark.parametrize("drift", ["scope", "namespace", "observer", "target", "result", "absence"])
async def test_query_history_reader_rejects_persisted_identity_or_result_drift(drift):
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-drift-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-drift", "a" * 64), allocation_id="b" * 32)
    kwargs = {"namespace": "qa:test", "observer_worker_id": "cleanup"}
    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        query_id = await store.begin_target_query(task_id, lease, **kwargs)
        await store.finish_target_query(task_id, lease, query_id, query_observation(lease), **kwargs)
        row = (await store.list_target_queries(task_id, lease, namespace="qa:test"))[0]
        column = "result" if drift in {"result", "absence"} else "request"
        data = row[column]
        if drift == "scope": data["scope"] = "retry_authorized"
        if drift == "namespace": data["lease_namespace"] = "foreign"
        if drift == "observer": data["observer_worker_id"] = ""
        if drift == "target": data["lease"]["external_resource_id"] = "c" * 64
        if drift == "result": data["status"] = "present"
        if drift == "absence": data["absence_observation"]["container_id"] = "c" * 64
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET {}=%s::jsonb WHERE query_id=%s").format(
                store._queries, sql.Identifier(column)), (json.dumps(data), query_id))
        before = await asyncio.to_thread(store._read_sync, task_id)
        with pytest.raises(ValueError):
            await store.list_target_queries(task_id, lease, namespace="qa:test")
        assert await asyncio.to_thread(store._read_sync, task_id) == before
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


async def test_concurrent_query_intents_and_result_writes_do_not_overwrite_history():
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-concurrent-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-concurrent", "a" * 64), allocation_id="b" * 32)
    kwargs = {"namespace": "qa:test", "observer_worker_id": "cleanup"}
    observation = DockerResourceQueryObservation(status="present", reason_code="container_present",
        observed_at=datetime.now(timezone.utc))
    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        query_ids = await asyncio.gather(*(store.begin_target_query(task_id, lease, **kwargs) for _ in range(4)))
        await asyncio.gather(*(store.finish_target_query(task_id, lease, query_id, observation, **kwargs)
            for query_id in query_ids for _ in range(2)))
        rows = await store.list_target_queries(task_id, lease, namespace="qa:test")
        assert len(rows) == len({row["sequence"] for row in rows}) == 4
        assert {row["query_id"] for row in rows} == set(query_ids)
        assert all(row["result"] == observation.model_dump(mode="json") for row in rows)
        receipt = await asyncio.to_thread(store._read_sync, task_id)
        assert receipt["status"] == "running" and receipt["attempts"] == 1
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


async def test_request_context_without_worker_keeps_adapter_and_query_observer_consistent():
    settings = get_settings()
    store = PostgresResourceCleanupStore(settings)
    await store.initialize()
    task_id = f"query-context-{uuid4().hex}"
    lease = replace(expired_lease("docker", "slot-context", "a" * 64), allocation_id="b" * 32)
    manager = Manager()
    manager.namespace = "qa:test"
    class Allocations:
        async def get_many(self, ids, *, namespace):
            return {lease.allocation_id: {"allocation_id": lease.allocation_id, "lease_namespace": namespace,
                "lease_record": lease.__dict__, "container_id": lease.external_resource_id}}
    class Docker:
        async def container_exists(self, _target):
            return False
    callback = DockerResourceCleanup(settings, allocations=Allocations(), namespace=manager.namespace, docker=Docker())
    try:
        await store.begin(task_id, lease, worker_id="original-worker")
        with bind_request_context(session_id="query-session-without-worker"):
            await ResourceCleanupTaskHandler(store, {"docker": callback}, manager=manager)(QueuedTask(
                "context-0", {"task_type": "cleanup_task", "task_id": task_id, **lease.__dict__}))
        row = (await store.list_target_queries(task_id, lease, namespace=manager.namespace))[0]
        assert row["request"]["observer_worker_id"] == "cleanup"
        assert row["result"]["absence_observation"]["observer_worker_id"] == "cleanup"
        assert (await store.reconcile(task_id, lease)).status == "completed"
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE task_id=%s").format(store._table), (task_id,))


@pytest_asyncio.fixture
async def failed_cleanup():
    if os.environ.get("RUN_LIVE_REDIS_TESTS")!="1":
        pytest.skip("requires live Redis")
    settings=get_settings().model_copy(deep=True)
    suffix=uuid4().hex[:12]
    settings.database.postgres_resource_cleanup_table="cleanup_failure_"+suffix
    settings.database.postgres_resource_allocation_table="cleanup_allocation_"+suffix
    namespace="qa:test:cleanup-failure:"+suffix
    stream=namespace+":cleanup"
    store=PostgresResourceCleanupStore(settings)
    allocations=PostgresResourceAllocationStore(settings)
    manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=namespace,cleanup_stream=stream)
    delivery=RedisTaskQueue(settings.database.redis_url,stream=stream,group="failure-recovery",retention_seconds=0)
    try:
        await store.initialize()
        await allocations.initialize()
        await manager.connect()
        await delivery.connect()
        lease=await manager.acquire(resource_type="docker",resource_id="controlled-slot",worker_id="original",
            lease_seconds=60,session_id="controlled-session",attempt_id="controlled-attempt")
        allocation_id=uuid4().hex
        await allocations.prepare(allocation_id,lease,namespace=namespace,container_name="controlled-container")
        assert await manager.prepare_allocation(lease,allocation_id)
        await allocations.bind(allocation_id,"a"*64)
        assert await manager.bind(lease,"a"*64)
        assert await manager.retire(lease)
        tasks=await delivery.consume(consumer="controlled-consumer",count=1,block_ms=5)
        assert len(tasks)==1
        task=tasks[0]
        expired=type(expired_lease("docker","unused")).from_payload(task.payload)
        yield SimpleNamespace(settings=settings,store=store,allocations=allocations,manager=manager,
            queue=delivery,task=task,lease=expired,namespace=namespace)
    finally:
        if manager._client is not None:
            keys=[key async for key in manager._client.scan_iter(match=namespace+":*")]
            if keys:
                await manager._client.delete(*keys)
        await delivery.close()
        await manager.close()
        with postgres_connect(settings) as conn,conn.cursor() as cur:
            for table in (store._queries,store._table,allocations._table):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))


def cleanup_original(h):
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT to_jsonb(r) AS original FROM {} r WHERE task_id=%s").format(h.store._table),
            (h.task.payload["task_id"],))
        return cur.fetchone()["original"]


@pytest.mark.parametrize("field", ["external_resource_id", "project_id", "session_id", "turn_id", "run_id",
    "run_item_id", "attempt_id", "worker_id", "request_id", "trace_id"])
async def test_first_docker_cleanup_cannot_settle_a_different_allocation_context(failed_cleanup, field):
    # §1295 left bound allocations with no receipts and no container in inventory.
    # Change one field on a fresh delivery, retaining the actual fence and token.
    h = failed_cleanup
    payload = {**h.task.payload, field: "b" * 64 if field == "external_resource_id" else "different"}
    changed = replace(h.lease, **{field: payload[field]})
    calls = []

    class EmptyInventory:
        async def list_containers(self, *, cleanup_filter):
            calls.append("list")
            return []

        async def container_exists(self, target):
            calls.append("exists")
            return False

    callback = DockerResourceCleanup(h.settings, allocations=h.allocations, namespace=h.namespace, docker=EmptyInventory())
    handler = ResourceCleanupTaskHandler(h.store, {"docker": callback}, manager=h.manager)
    assert (await callback.query_target(changed)).reason_code == "allocation_identity_mismatch"
    usage = await h.manager.usage_snapshot()
    pending = await h.manager.list_cleanup_pending()
    assert usage["global:all"] == 1 and len(pending) == 1
    task = QueuedTask(h.task.message_id, payload)
    try:
        await handler(task)
    except ValueError as exc:
        assert "durable intent" in str(exc)
    else:
        pytest.fail(f"drift accepted: status={cleanup_original(h)['status']}, "
            f"remaining_quota={(await h.manager.usage_snapshot()).get('global:all', 0)}")
    original = cleanup_original(h)
    assert original["status"] == "failed" and original["error_type"] == "ValueError"
    with pytest.raises(TaskDeferred):
        await handler(task)
    queries = await h.store.list_target_queries(payload["task_id"], changed, namespace=h.namespace)
    assert len(queries) == 1 and queries[0]["result"]["reason_code"] == "allocation_identity_mismatch"
    assert calls == [] and cleanup_original(h) == original
    assert await h.manager.usage_snapshot() == usage and await h.manager.list_cleanup_pending() == pending
    assert len(await h.queue.pending()) == 1


@pytest.mark.parametrize("outcome",["absent","present","query_failed"])
async def test_failed_delete_queries_original_without_reclaim_or_reexecution(failed_cleanup,outcome):
    from src.application.docker_management_service import DockerUnavailableError
    h=failed_cleanup
    deletes,queries=[],[]
    class Docker:
        async def list_containers(self, *, cleanup_filter):
            return [{"id":"a"*64,"name":"controlled-container","labels":
                f"enterprise-ai-qa-agent=managed,qa.allocation_id={h.lease.allocation_id},qa.lease_namespace={h.namespace},"
                f"qa.resource_id={h.lease.resource_id},qa.fencing_token={h.lease.fencing_token}"}]
        async def remove_container(self,container_id,*,force):
            deletes.append(container_id)
            if len(deletes)>1:
                raise AssertionError("unknown delete was dispatched again")
            raise DockerCommandError("controlled delete effect unknown")
        async def container_exists(self,container_id):
            assert cleanup_original(h)==original,"failed receipt was reclaimed before its target query"
            queries.append(container_id)
            if outcome=="query_failed":
                raise DockerUnavailableError("private target query body")
            return outcome=="present"
    callback=DockerResourceCleanup(h.settings,allocations=h.allocations,namespace=h.namespace,docker=Docker())
    handler=ResourceCleanupTaskHandler(h.store,{"docker":callback},manager=h.manager)
    with pytest.raises(DockerCommandError):
        await handler(h.task)
    original=cleanup_original(h)
    assert original["status"]=="failed" and original["attempts"]==1
    assert (await h.manager.usage_snapshot())["global:all"]==1
    if outcome=="absent":
        await handler(h.task)
    else:
        with pytest.raises(TaskDeferred):
            await handler(h.task)
    rows=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert len(rows)==1 and rows[0]["request"]["schema_version"]==2
    assert rows[0]["request"]["failure_receipt_sha256"]==approval_value_hash(original)
    assert rows[0]["result"]["status"]=={"absent":"absent","present":"present","query_failed":"unknown"}[outcome]
    assert cleanup_original(h)==original and deletes==["a"*64] and queries==["a"*64]
    if outcome=="absent":
        assert await h.manager.usage_snapshot()=={}
        report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.namespace)
        assert report.status=="observed_absent" and report.receipt_status=="failed"
        assert report.target_query_id==rows[0]["query_id"] and report.terminal_status is None
        await handler(h.task)
        assert await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)==rows
        assert deletes==["a"*64] and queries==["a"*64] and cleanup_original(h)==original
    else:
        assert (await h.manager.usage_snapshot())["global:all"]==1


async def test_cleanup_failure_diagnostic_keeps_identity_and_type_without_private_response(failed_cleanup,caplog):
    h=failed_cleanup
    async def failed(_lease):
        raise RuntimeError("private cleanup response body")
    with pytest.raises(RuntimeError,match="private cleanup response body"):
        await ResourceCleanupTaskHandler(h.store,{"docker":failed},manager=h.manager)(h.task)
    assert "private cleanup response body" not in caplog.text
    record=next(r for r in caplog.records if r.message=="resource_lease_external_cleanup_failed")
    assert record.error_type=="RuntimeError" and record.task_id==h.task.payload["task_id"]
    assert record.resource_id==h.lease.resource_id and cleanup_original(h)["status"]=="failed"


async def prepare_failed_cleanup(h):
    async def failed(_lease):
        raise ConnectionError("controlled cleanup response lost")
    with pytest.raises(ConnectionError):
        await ResourceCleanupTaskHandler(h.store,{"docker":failed},manager=h.manager)(h.task)
    return cleanup_original(h)


def failure_absence(h,observer="cleanup"):
    absence=DockerResourceAbsenceObservation(container_id=h.lease.external_resource_id,
        allocation_id=h.lease.allocation_id,lease_namespace=h.namespace,observer_worker_id=observer,
        observed_at=datetime.now(timezone.utc))
    return DockerResourceQueryObservation(status="absent",reason_code="container_absent",
        observed_at=absence.observed_at,absence_observation=absence)


async def record_failed_absence(h):
    task_id=h.task.payload["task_id"]
    args={"namespace":h.namespace,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(task_id,h.lease,**args)
    result=failure_absence(h)
    await h.store.finish_target_query(task_id,h.lease,query_id,result,**args)
    return query_id,result


async def test_observed_absent_report_cannot_omit_its_independent_target_proof(failed_cleanup):
    h=failed_cleanup
    await prepare_failed_cleanup(h)
    report=await h.store.reconcile(h.task.payload["task_id"],h.lease)
    data={**report.model_dump(mode="json"),"status":"observed_absent","reason_code":"failed_receipt_target_absent"}
    with pytest.raises(ValueError,match="target"):
        ResourceCleanupReconciliation.model_validate_json(json.dumps(data))


async def test_orphan_delivery_alias_queries_original_failed_operation_instead_of_deleting_again(failed_cleanup):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    calls=[]
    class Observer:
        async def __call__(self,_lease):
            raise AssertionError("orphan delivery bypassed the original failed cleanup")
        async def query_target(self,lease):
            calls.append(lease.external_resource_id)
            return DockerResourceQueryObservation(status="present",reason_code="container_present",observed_at=datetime.now(timezone.utc))
    alias={**h.task.payload,"task_id":"task_cleanup_orphan_"+h.lease.allocation_id+"_"+h.lease.external_resource_id,
        "cleanup_reason":"orphan_inventory"}
    await h.queue.enqueue(alias)
    deliveries=await h.queue.consume(consumer="orphan-observer",count=1,block_ms=5)
    assert len(deliveries)==1
    with pytest.raises(TaskDeferred):
        await ResourceCleanupTaskHandler(h.store,{"docker":Observer()},manager=h.manager)(deliveries[0])
    assert calls==[h.lease.external_resource_id] and cleanup_original(h)==original
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT count(*) AS total FROM {}").format(h.store._table))
        assert cur.fetchone()["total"]==1
    assert len(await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace))==1
    assert (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.parametrize("field",["trace_id","request_id","project_id"])
async def test_same_external_operation_cannot_be_redispatched_by_changing_delivery_context(failed_cleanup,field):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    class Forbidden:
        async def __call__(self,_lease):
            raise AssertionError("context drift created another external cleanup")
    alias={**h.task.payload,"task_id":"context-alias-"+uuid4().hex,field:"different"}
    with pytest.raises(ValueError,match="identity"):
        await ResourceCleanupTaskHandler(h.store,{"docker":Forbidden()},manager=h.manager)(QueuedTask("alias-0",alias))
    assert cleanup_original(h)==original
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT count(*) AS total FROM {}").format(h.store._table))
        assert cur.fetchone()["total"]==1
    assert (await h.manager.usage_snapshot())["global:all"]==1


async def test_alias_readonly_and_completed_consumer_use_the_same_original_binding(failed_cleanup):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    query_id,_=await record_failed_absence(h)
    alias="readonly-alias-"+uuid4().hex
    report=await h.store.reconcile(alias,h.lease,namespace=h.namespace)
    assert report.status=="observed_absent" and report.task_id==alias
    assert report.receipt_task_id==h.task.payload["task_id"] and report.receipt_status=="failed"
    assert report.target_query_id==query_id
    assert await h.store.completed(alias,allocation_id=h.lease.allocation_id,lease=h.lease,namespace=h.namespace)
    assert cleanup_original(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.parametrize("field",["error_type","attempts","worker_id","updated_at","record"])
async def test_failed_query_cannot_close_a_changed_original(failed_cleanup,field):
    h=failed_cleanup
    await prepare_failed_cleanup(h)
    query_id,result=await record_failed_absence(h)
    changes={"error_type":"'changed'","attempts":"attempts+1","worker_id":"'changed'",
        "updated_at":"updated_at+interval '1 second'","record":"jsonb_set(record,'{project_id}','\"changed\"')"}
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET {}={} WHERE task_id=%s").format(
            h.store._table,sql.Identifier(field),sql.SQL(changes[field])),(h.task.payload["task_id"],))
    changed=cleanup_original(h)
    with pytest.raises(ValueError):
        await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    with pytest.raises(ValueError):
        await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="later",namespace=h.namespace)
    with pytest.raises(ValueError):
        await h.store.complete_observed_absence(h.task.payload["task_id"],h.lease,result.absence_observation,namespace=h.namespace)
    assert cleanup_original(h)==changed and (await h.manager.usage_snapshot())["global:all"]==1


@pytest.mark.parametrize("change",["version","scope","digest","method","observer","target","status"])
async def test_failed_query_proof_drift_never_grants_finalization(failed_cleanup,change):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    query_id,_=await record_failed_absence(h)
    row=(await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace))[0]
    column="result" if change in {"target","status"} else "request"
    data=row[column]
    if change=="version": data["schema_version"]=3
    if change=="scope": data["scope"]="cleanup_retry_allowed"
    if change=="digest": data["failure_receipt_sha256"]="0"*64
    if change=="method": data["method"]="unproven"
    if change=="observer": data["observer_worker_id"]="other"
    if change=="target": data["absence_observation"]["container_id"]="b"*64
    if change=="status": data["status"]="present"
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET {}=%s::jsonb WHERE query_id=%s").format(h.store._queries,sql.Identifier(column)),
            (json.dumps(data),query_id))
    with pytest.raises(ValueError):
        await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    with pytest.raises(ValueError):
        await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="later",namespace=h.namespace)
    with pytest.raises(ValueError):
        await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert cleanup_original(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


async def test_legacy_running_query_shape_cannot_be_upgraded_to_failed_settlement(failed_cleanup):
    h=failed_cleanup
    task_id=h.task.payload["task_id"]
    await h.store.begin(task_id,h.lease,worker_id="original")
    args={"namespace":h.namespace,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(task_id,h.lease,**args)
    await h.store.finish(task_id,worker_id="original",status="failed",error_type="ConnectionError")
    original=cleanup_original(h)
    result=failure_absence(h)
    await h.store.finish_target_query(task_id,h.lease,query_id,result,**args)
    rows=await h.store.list_target_queries(task_id,h.lease,namespace=h.namespace)
    request=rows[0]["request"]
    assert request["schema_version"]==1 and "failure_receipt_sha256" not in request
    assert ResourceCleanupTargetQueryRequest.model_validate_json(json.dumps(request)).model_dump(mode="json")==request
    assert (await h.store.begin(task_id,h.lease,worker_id="later",namespace=h.namespace)).status=="in_progress"
    with pytest.raises(ValueError,match="original-bound"):
        await h.store.complete_observed_absence(task_id,h.lease,result.absence_observation,namespace=h.namespace)
    assert (await h.store.reconcile(task_id,h.lease,namespace=h.namespace)).status=="unknown"
    assert cleanup_original(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


async def test_concurrent_delivery_aliases_admit_one_external_cleanup_operation(failed_cleanup):
    h=failed_cleanup
    calls=[]
    async def cleaned(lease):
        calls.append(lease.external_resource_id)
        await asyncio.sleep(.02)
    handler=ResourceCleanupTaskHandler(h.store,{"docker":cleaned},manager=h.manager)
    deliveries=[QueuedTask(f"{i}-0",{**h.task.payload,"task_id":"alias-"+uuid4().hex}) for i in range(4)]
    results=await asyncio.gather(*(handler(task) for task in deliveries),return_exceptions=True)
    assert all(result is None or isinstance(result,TaskDeferred) for result in results),results
    assert calls==[h.lease.external_resource_id] and await h.manager.usage_snapshot()=={}
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("SELECT * FROM {}").format(h.store._table))
        rows=cur.fetchall()
    assert len(rows)==1 and rows[0]["status"]=="completed" and rows[0]["attempts"]==1
    await handler(h.task)
    report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert report.status=="completed" and report.receipt_task_id==rows[0]["task_id"]
    assert await h.store.completed(h.task.payload["task_id"],allocation_id=h.lease.allocation_id,lease=h.lease,namespace=h.namespace)
    assert calls==[h.lease.external_resource_id]


async def test_ambiguous_historical_receipts_are_not_selected_by_terminal_status(failed_cleanup):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    with postgres_connect(h.settings) as conn,conn.cursor() as cur:
        cur.execute(sql.SQL("INSERT INTO {} (task_id,record,status,worker_id) VALUES (%s,%s::jsonb,'completed','legacy')").format(
            h.store._table),("legacy-alias-"+uuid4().hex,json.dumps(original["record"])))
    with pytest.raises(ValueError,match="ambiguous"):
        await h.store.begin(h.task.payload["task_id"],h.lease,worker_id="later",namespace=h.namespace)
    report=await h.store.reconcile(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert report.status=="drifted" and report.reason_code=="receipt_operation_ambiguous"
    assert cleanup_original(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


async def test_historical_absence_cannot_release_a_replacement_owner(failed_cleanup):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    await record_failed_absence(h)
    assert await h.manager.complete_cleanup(h.lease)
    current=await h.manager.acquire(resource_type="docker",resource_id=h.lease.resource_id,
        worker_id="replacement",lease_seconds=60)
    async def forbidden(_lease):
        raise AssertionError("historical cleanup was dispatched")
    await ResourceCleanupTaskHandler(h.store,{"docker":forbidden},manager=h.manager)(h.task)
    assert (await h.manager.usage_snapshot())["global:all"]==1
    assert current.fencing_token>h.lease.fencing_token and (await h.manager.list_active())[0]["worker_id"]=="replacement"
    assert cleanup_original(h)==original


class ReadOnlyCleanupTarget:
    def __init__(self,trace=None):
        self.trace=trace
        self.queries=[]
    async def container_exists(self,target):
        self.queries.append(target)
        if self.trace is not None:
            self.trace.put("target_queried")
        return False
    async def list_containers(self, *, cleanup_filter):
        raise AssertionError("reconciliation reentered destructive cleanup")


def cleanup_recovery_process(settings_data,namespace,stream,window,entered,trace):
    async def run():
        settings=Settings.model_validate(settings_data)
        manager=RedisResourceLeaseManager(settings.database.redis_url,key_prefix=namespace,cleanup_stream=stream)
        delivery=RedisTaskQueue(settings.database.redis_url,stream=stream,group="failure-recovery",retention_seconds=0)
        store=PostgresResourceCleanupStore(settings)
        callback=DockerResourceCleanup(settings,namespace=namespace,docker=ReadOnlyCleanupTarget(trace))
        async def pause(event):
            trace.put(event)
            entered.set()
            await asyncio.Event().wait()
        request,result,finalize=store.begin_target_query,store.finish_target_query,manager.complete_cleanup
        async def requested(*args,**kwargs):
            value=await request(*args,**kwargs)
            if window=="requested":
                await pause("request_committed")
            return value
        async def recorded(*args,**kwargs):
            await result(*args,**kwargs)
            if window=="recorded":
                await pause("result_committed")
        async def finalized(*args,**kwargs):
            value=await finalize(*args,**kwargs)
            if window=="finalized":
                await pause("quota_finalized")
            return value
        store.begin_target_query,store.finish_target_query,manager.complete_cleanup=requested,recorded,finalized
        await manager.connect()
        await delivery.connect()
        try:
            worker=RedisTaskWorker(delivery,consumer="independent-reconciler",reclaim_idle_ms=1,block_ms=5,
                handler=ResourceCleanupTaskHandler(store,{"docker":callback},manager=manager))
            await worker.run_once()
            raise AssertionError("independent cleanup missed its interruption window")
        finally:
            await delivery.close()
            await manager.close()
    trace.put("producer_started")
    asyncio.run(run())


@pytest.mark.parametrize("window",["requested","recorded","finalized"])
async def test_independent_query_worker_kill_keeps_failed_original_and_recovers_only_finalization(failed_cleanup,window,request):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    ctx=multiprocessing.get_context("spawn")
    entered,trace=ctx.Event(),ctx.Queue()
    process=ctx.Process(target=cleanup_recovery_process,args=(h.settings.model_dump(mode="json"),h.namespace,
        h.queue.stream,window,entered,trace))
    process.start()
    try:
        reached=await asyncio.to_thread(entered.wait,25)
        events=[]
        while True:
            try:
                events.append(trace.get_nowait())
            except process_queue.Empty:
                break
        request.node.user_properties.append(("producer_trace",json.dumps(events)))
        assert reached,f"cleanup missed {window}; exit={process.exitcode}; trace={events}"
        assert events.count("target_queried")==int(window!="requested")
        rows=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
        assert len(rows)==1 and (rows[0]["result"] is not None)==(window!="requested")
        assert bool(await h.manager.usage_snapshot())==(window!="finalized")
        assert (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==1
        assert cleanup_original(h)==original
    finally:
        if process.is_alive():
            process.terminate()
        await asyncio.to_thread(process.join,10)
        trace.close()
    assert not process.is_alive() and process.exitcode!=0
    target=ReadOnlyCleanupTarget()
    callback=DockerResourceCleanup(h.settings,namespace=h.namespace,docker=target)
    worker=RedisTaskWorker(h.queue,consumer="replacement-reconciler",reclaim_idle_ms=1,block_ms=5,
        handler=ResourceCleanupTaskHandler(h.store,{"docker":callback},manager=h.manager))
    assert await worker.run_once()==1
    after=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert len(after)==(2 if window=="requested" else 1) and after[:len(rows)]==rows
    assert target.queries==([h.lease.external_resource_id] if window=="requested" else [])
    assert cleanup_original(h)==original and await h.manager.usage_snapshot()=={}
    assert (await h.queue._client.xpending(h.queue.stream,h.queue.group))["pending"]==0


@pytest.mark.parametrize("boundary",["observing","recorded"])
async def test_actual_query_cancellation_preserves_intent_or_result_and_never_retries_delete(failed_cleanup,boundary):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    entered=asyncio.Event()
    result_writer=h.store.finish_target_query
    class Observer:
        async def __call__(self,_lease):
            raise AssertionError("query cancellation authorized external cleanup")
        async def query_target(self,_lease):
            if boundary=="observing":
                entered.set()
                await asyncio.Event().wait()
            return failure_absence(h)
    async def paused_result(*args,**kwargs):
        await result_writer(*args,**kwargs)
        entered.set()
        await asyncio.Event().wait()
    if boundary=="recorded":
        h.store.finish_target_query=paused_result
    handler=ResourceCleanupTaskHandler(h.store,{"docker":Observer()},manager=h.manager)
    pending=asyncio.create_task(handler(h.task))
    try:
        await asyncio.wait_for(entered.wait(),15)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        if not pending.done():
            pending.cancel()
        await asyncio.gather(pending,return_exceptions=True)
        h.store.finish_target_query=result_writer
    rows=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert len(rows)==1 and (rows[0]["result"] is not None)==(boundary=="recorded")
    target=ReadOnlyCleanupTarget()
    await ResourceCleanupTaskHandler(h.store,{"docker":DockerResourceCleanup(h.settings,namespace=h.namespace,docker=target)},
        manager=h.manager)(h.task)
    after=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    assert after[:len(rows)]==rows and len(after)==(2 if boundary=="observing" else 1)
    assert cleanup_original(h)==original and await h.manager.usage_snapshot()=={}


@pytest.mark.parametrize("change",["original","query"])
async def test_query_result_transaction_rejects_triggered_original_or_evidence_drift(failed_cleanup,change):
    h=failed_cleanup
    original=await prepare_failed_cleanup(h)
    args={"namespace":h.namespace,"observer_worker_id":"cleanup"}
    query_id=await h.store.begin_target_query(h.task.payload["task_id"],h.lease,**args)
    before=await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)
    function="cleanup_failure_fn_"+uuid4().hex[:12]
    mutation=sql.SQL("UPDATE {} SET error_type='changed-by-trigger' WHERE task_id=NEW.task_id;").format(h.store._table)
    # The function body has no runtime parameters; quote the synthetic target as
    # a SQL literal before nesting the statement in the trigger definition.
    if change=="query":
        mutation=sql.SQL("UPDATE {} SET result=jsonb_set(result,'{{absence_observation,container_id}}',{}::jsonb) WHERE query_id=NEW.query_id;").format(
            h.store._queries,sql.Literal(json.dumps("b"*64)))
    try:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE FUNCTION {}() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN IF NEW.result IS NOT NULL AND OLD.result IS NULL THEN {} END IF; RETURN NEW; END $$").format(
                sql.Identifier(function),mutation))
            cur.execute(sql.SQL("CREATE TRIGGER drift_result AFTER UPDATE ON {} FOR EACH ROW EXECUTE FUNCTION {}()").format(
                h.store._queries,sql.Identifier(function)))
        with pytest.raises(ValueError):
            await h.store.finish_target_query(h.task.payload["task_id"],h.lease,query_id,failure_absence(h),**args)
        assert cleanup_original(h)==original
        assert await h.store.list_target_queries(h.task.payload["task_id"],h.lease,namespace=h.namespace)==before
        assert (await h.manager.usage_snapshot())["global:all"]==1
    finally:
        with postgres_connect(h.settings) as conn,conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TRIGGER IF EXISTS drift_result ON {}").format(h.store._queries))
            cur.execute(sql.SQL("DROP FUNCTION IF EXISTS {}()").format(sql.Identifier(function)))


@pytest.mark.parametrize("status",["running","failed"])
async def test_later_bound_target_cannot_bypass_an_unresolved_allocation_cleanup(failed_cleanup,status):
    h=failed_cleanup
    unbound=replace(h.lease,external_resource_id=None)
    await h.store.begin(h.task.payload["task_id"],unbound,worker_id="original")
    if status=="failed":
        await h.store.finish(h.task.payload["task_id"],worker_id="original",status="failed",error_type="ConnectionError")
    original=cleanup_original(h)
    async def forbidden(_lease):
        raise AssertionError("later target bypassed an unresolved allocation cleanup")
    alias=QueuedTask("target-0",{**h.task.payload,"task_id":"target-alias-"+uuid4().hex})
    with pytest.raises(ValueError,match="unresolved"):
        await ResourceCleanupTaskHandler(h.store,{"docker":forbidden},manager=h.manager)(alias)
    assert cleanup_original(h)==original and (await h.manager.usage_snapshot())["global:all"]==1


async def test_verified_late_target_after_completed_empty_scan_remains_a_separate_cleanup(failed_cleanup):
    h=failed_cleanup
    await h.store.begin(h.task.payload["task_id"],replace(h.lease,external_resource_id=None),worker_id="original")
    await h.store.finish(h.task.payload["task_id"],worker_id="original",status="completed")
    original=cleanup_original(h)
    calls=[]
    async def cleaned(lease):
        calls.append(lease.external_resource_id)
    alias_id="late-target-"+uuid4().hex
    await ResourceCleanupTaskHandler(h.store,{"docker":cleaned},manager=h.manager)(QueuedTask("late-0",{**h.task.payload,"task_id":alias_id}))
    assert calls==[h.lease.external_resource_id] and cleanup_original(h)==original
    assert await h.store.completed(alias_id,allocation_id=h.lease.allocation_id,lease=h.lease,namespace=h.namespace)
    assert await h.manager.usage_snapshot()=={}
