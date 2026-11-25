"""Real PostgreSQL Outbox + Redis Worker + RediSearch rebuild acceptance."""

from __future__ import annotations

import asyncio
import multiprocessing
import os
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.application.context.memory_vector_rebuild_service import (
    MemoryVectorRebuildService,
)
from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.redis_vector_store import RedisVectorStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_vector_rebuild_job_store import (
    PostgresVectorRebuildJobStore,
)
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.vector_rebuild_task_handler import VectorRebuildTaskHandler
from src.schemas.memory import MemoryVectorRecord


def _run_vector_rebuild_worker_process(
    suffix,
    version,
    stream,
    group,
    job_table,
    worker_id,
    first_write_ready=None,
    pause_after_first_write=False,
    replication_ready=None,
    pause_after_replication=False,
    activation_ready=None,
    pause_after_activation=False,
    completion_ready=None,
    pause_after_completion=False,
    validation_ready=None,
    pause_after_validation=False,
):
    async def run():
        settings = get_settings().model_copy(deep=True)
        settings.database = settings.database.model_copy(
            update={"postgres_vector_rebuild_job_table": job_table},
        )

        class Memory:
            records = [
                MemoryVectorRecord(
                    id="memory-1",
                    embedding=[1.0, 0.0],
                    stale=False,
                    metadata={
                        "embedding_version": version,
                        "embedding_dimension": 2,
                        "project_id": "acceptance",
                    },
                ),
                MemoryVectorRecord(
                    id="memory-2",
                    embedding=[0.0, 1.0],
                    stale=False,
                    metadata={
                        "embedding_version": version,
                        "embedding_dimension": 2,
                        "project_id": "acceptance",
                    },
                ),
            ]

            async def vector_inventory(self, embedding_version):
                return {2: 2} if embedding_version == version else {}

            async def list_vector_records(self, embedding_version, *, after_id=None, limit=64):
                assert embedding_version == version
                return [
                    item
                    for item in self.records
                    if after_id is None or item.id > after_id
                ][:limit]

        class IsolatedVectorStore(RedisVectorStore):
            def __init__(self, redis_url):
                super().__init__(redis_url)
                self.write_count = 0

            def index_name(self, entity, embedding_version):
                return f"qa:test:{suffix}:index:{entity}:{embedding_version}"

            def prefix(self, entity, embedding_version):
                return f"qa:test:{suffix}:doc:{entity}:{embedding_version}:"

            def active_key(self, entity):
                return f"qa:test:{suffix}:active:{entity}"

            async def upsert(self, **kwargs):
                key = await super().upsert(**kwargs)
                self.write_count += 1
                if pause_after_first_write and self.write_count == 1:
                    first_write_ready.set()
                    await asyncio.Event().wait()
                if pause_after_replication and self.write_count == 2:
                    replication_ready.set()
                    await asyncio.Event().wait()
                return key

            async def activate_index(self, **kwargs):
                index = await super().activate_index(**kwargs)
                if pause_after_activation:
                    activation_ready.set()
                    await asyncio.Event().wait()
                return index

            async def validate_replica(self, **kwargs):
                result = await super().validate_replica(**kwargs)
                if pause_after_validation:
                    validation_ready.set()
                    await asyncio.Event().wait()
                return result

        class IsolatedJobStore(PostgresVectorRebuildJobStore):
            async def complete(self, *args, **kwargs):
                completed = await super().complete(*args, **kwargs)
                if completed and pause_after_completion:
                    completion_ready.set()
                    await asyncio.Event().wait()
                return completed

        queue = RedisTaskQueue(settings.database.redis_url, stream=stream, group=group)
        vector = IsolatedVectorStore(settings.database.redis_url)
        await queue.connect()
        try:
            service = MemoryVectorRebuildService(
                Memory(), vector, batch_size=1,
                validation_timeout_seconds=5, validation_poll_interval_seconds=0.05,
            )
            worker = RedisTaskWorker(
                queue,
                consumer=worker_id,
                handler=VectorRebuildTaskHandler(
                    service,
                    IsolatedJobStore(settings, lease_seconds=1),
                    worker_id=worker_id,
                ),
                block_ms=0,
                max_retries=1,
                reclaim_idle_ms=100,
                retry_base_ms=10,
                retry_max_ms=10,
                task_timeout_seconds=30,
            )
            deadline = asyncio.get_running_loop().time() + 5
            while not await worker.run_once():
                if asyncio.get_running_loop().time() >= deadline:
                    raise AssertionError("Vector rebuild child worker did not process one task")
                await asyncio.sleep(0.02)
        finally:
            await vector.close()
            await queue.close()

    asyncio.run(run())


@pytest.mark.skipif(
    os.getenv("RUN_LIVE_VECTOR_REBUILD_PIPELINE_TESTS") != "1",
    reason=(
        "set RUN_LIVE_VECTOR_REBUILD_PIPELINE_TESTS=1 for PostgreSQL/Redis "
        "vector task acceptance"
    ),
)
@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_mode", [
    "complete", "task_cancel", "task_cancel_after_activation", "worker_process_kill",
    "worker_process_kill_after_replication",
    "worker_process_kill_after_validation",
    "worker_process_kill_after_activation", "worker_process_kill_after_pg_complete",
])
async def test_live_vector_rebuild_task_pipeline(recovery_mode: str) -> None:
    interrupt_after_first_replica = recovery_mode != "complete"
    suffix = uuid4().hex[:12]
    task_id = f"task_{suffix}"
    version = f"emb_{suffix}"
    stream = f"qa:test:{suffix}:tasks:vector_rebuild"
    base = get_settings()
    settings = base.model_copy(
        update={
            "database": base.database.model_copy(
                update={
                    "postgres_task_outbox_table": f"test_outbox_{suffix}",
                    "postgres_vector_rebuild_job_table": f"test_vector_job_{suffix}",
                }
            )
        }
    )

    class Memory:
        records = [
            MemoryVectorRecord(
                id="memory-1",
                embedding=[1.0, 0.0],
                stale=False,
                metadata={
                    "embedding_version": version,
                    "embedding_dimension": 2,
                    "project_id": "acceptance",
                },
            ),
            MemoryVectorRecord(
                id="memory-2",
                embedding=[0.0, 1.0],
                stale=False,
                metadata={
                    "embedding_version": version,
                    "embedding_dimension": 2,
                    "project_id": "acceptance",
                },
            ),
        ]

        async def vector_inventory(self, embedding_version):
            return {2: 2} if embedding_version == version else {}

        async def list_vector_records(
            self, embedding_version, *, after_id=None, limit=64,
        ):
            assert embedding_version == version
            return [
                item
                for item in self.records
                if after_id is None or item.id > after_id
            ][:limit]

    first_replica_written = asyncio.Event()
    activation_completed = asyncio.Event()

    class IsolatedVectorStore(RedisVectorStore):
        def __init__(self, redis_url):
            super().__init__(redis_url)
            self.write_count = 0
            self.activation_pause_pending = True

        def index_name(self, entity, embedding_version):
            return f"qa:test:{suffix}:index:{entity}:{embedding_version}"

        def prefix(self, entity, embedding_version):
            return f"qa:test:{suffix}:doc:{entity}:{embedding_version}:"

        def active_key(self, entity):
            return f"qa:test:{suffix}:active:{entity}"

        async def upsert(self, **kwargs):
            key = await super().upsert(**kwargs)
            self.write_count += 1
            if recovery_mode == "task_cancel" and self.write_count == 1:
                first_replica_written.set()
                await asyncio.Event().wait()
            if recovery_mode == "worker_process_kill_after_replication" and self.write_count == 2:
                replication_complete.set()
                await asyncio.Event().wait()
            return key

        async def activate_index(self, **kwargs):
            index = await super().activate_index(**kwargs)
            if recovery_mode == "task_cancel_after_activation" and self.activation_pause_pending:
                self.activation_pause_pending = False
                activation_completed.set()
                await asyncio.Event().wait()
            return index

    outbox = PostgresTaskOutbox(settings)
    jobs = PostgresVectorRebuildJobStore(
        settings, lease_seconds=1 if interrupt_after_first_replica else 30,
    )
    queue = RedisTaskQueue(
        settings.database.redis_url,
        stream=stream,
        group=f"qa:test:{suffix}:workers",
    )
    vector = IsolatedVectorStore(settings.database.redis_url)
    index_name = vector.index_name("memory", version)
    try:
        await outbox.initialize()
        await jobs.initialize()
        await queue.connect()
        payload = {
            "schema_version": 1,
            "task_id": task_id,
            "task_type": "vector_rebuild_task",
            "request_id": f"req_{suffix}",
            "trace_id": f"trace_{suffix}",
            "session_id": None,
            "turn_id": None,
            "project_id": None,
            "run_id": None,
            "run_item_id": None,
            "attempt_id": None,
            "worker_id": None,
            "resource_id": None,
            "priority": 10,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "entity": "memory",
            "embedding_version": version,
            "activate": True,
            "payload": {},
        }
        assert await jobs.enqueue(
            task_id=task_id,
            embedding_version=version,
            activate=True,
            stream=stream,
            outbox_table=settings.database.postgres_task_outbox_table,
            payload=payload,
        )
        assert await outbox.relay_once(queue, limit=1) == 1

        service = MemoryVectorRebuildService(
            Memory(),
            vector,
            batch_size=1,
            validation_timeout_seconds=5,
            validation_poll_interval_seconds=0.05,
        )
        worker = RedisTaskWorker(
            queue,
            consumer=f"worker-{suffix}",
            handler=VectorRebuildTaskHandler(
                service, jobs, worker_id=f"worker-{suffix}",
            ),
            block_ms=0,
            max_retries=1,
            reclaim_idle_ms=100 if interrupt_after_first_replica else 1000,
            retry_base_ms=10,
            retry_max_ms=10,
            task_timeout_seconds=30,
        )
        async def wait_for_lease_expiry():
            def read_expiration():
                with postgres_connect(settings) as conn, conn.cursor() as cur:
                    cur.execute(
                        f"SELECT lease_expires_at <= NOW() AS expired "
                        f"FROM {settings.database.postgres_vector_rebuild_job_table} "
                        "WHERE task_id = %s",
                        (task_id,),
                    )
                    row = cur.fetchone()
                return bool(row and row["expired"])

            deadline = asyncio.get_running_loop().time() + 5
            while not await asyncio.to_thread(read_expiration):
                if asyncio.get_running_loop().time() >= deadline:
                    pytest.fail("Interrupted vector rebuild PostgreSQL lease did not expire")
                await asyncio.sleep(0.02)

        if recovery_mode in {"task_cancel", "task_cancel_after_activation"}:
            first_attempt = asyncio.create_task(worker.run_once())
            try:
                cancelled_after_activation = recovery_mode == "task_cancel_after_activation"
                reached_cancel_point = activation_completed if cancelled_after_activation else first_replica_written
                await asyncio.wait_for(reached_cancel_point.wait(), timeout=10)
                interrupted = await jobs.get(task_id)
                assert interrupted is not None
                assert interrupted.status == (
                    "index_validating" if cancelled_after_activation else "index_building"
                )
                assert interrupted.replicated == (2 if cancelled_after_activation else 0)
                assert interrupted.last_error_type is None
                if cancelled_after_activation:
                    assert await vector.document_count(entity="memory", embedding_version=version) == 2
                    assert await vector.get_active_version(entity="memory") == version
                    assert interrupted.active_index is None
                else:
                    assert await vector._client.exists(
                        vector.prefix("memory", version) + "memory-1",
                    ) == 1
                    assert await vector.get_active_version(entity="memory") is None
                assert len(await queue.pending()) == 1

                first_attempt.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await first_attempt
            finally:
                if not first_attempt.done():
                    first_attempt.cancel()
                await asyncio.gather(first_attempt, return_exceptions=True)

            await wait_for_lease_expiry()
            recovery_consumer = f"worker-{suffix}-recovered"
            recovery = RedisTaskWorker(
                queue,
                consumer=recovery_consumer,
                handler=VectorRebuildTaskHandler(
                    service, jobs, worker_id=recovery_consumer,
                ),
                block_ms=0,
                max_retries=1,
                reclaim_idle_ms=100,
                retry_base_ms=10,
                retry_max_ms=10,
                task_timeout_seconds=30,
            )
            assert await recovery.run_once() == 1
            assert await queue.pending() == []
        elif recovery_mode in {
            "worker_process_kill",
            "worker_process_kill_after_replication",
            "worker_process_kill_after_validation",
            "worker_process_kill_after_activation",
            "worker_process_kill_after_pg_complete",
        }:
            spawn = multiprocessing.get_context("spawn")
            first_write_ready = spawn.Event()
            replication_complete = spawn.Event()
            activation_ready = spawn.Event()
            completion_ready = spawn.Event()
            validation_ready = spawn.Event()
            worker_id = f"worker-{suffix}"
            kill_after_first_write = recovery_mode == "worker_process_kill"
            kill_after_replication = recovery_mode == "worker_process_kill_after_replication"
            kill_after_validation = recovery_mode == "worker_process_kill_after_validation"
            kill_after_activation = recovery_mode == "worker_process_kill_after_activation"
            kill_after_pg_complete = recovery_mode == "worker_process_kill_after_pg_complete"
            ready_event = (
                first_write_ready if kill_after_first_write
                else replication_complete if kill_after_replication
                else validation_ready if kill_after_validation
                else activation_ready if kill_after_activation
                else completion_ready
            )
            killed_worker = spawn.Process(
                target=_run_vector_rebuild_worker_process,
                args=(
                    suffix, version, stream, f"qa:test:{suffix}:workers",
                    settings.database.postgres_vector_rebuild_job_table, worker_id,
                    first_write_ready if kill_after_first_write else None,
                    kill_after_first_write,
                    replication_complete if kill_after_replication else None,
                    kill_after_replication,
                    activation_ready if kill_after_activation else None,
                    kill_after_activation,
                    completion_ready if kill_after_pg_complete else None,
                    kill_after_pg_complete,
                    validation_ready if kill_after_validation else None,
                    kill_after_validation,
                ),
            )
            killed_worker.start()
            try:
                assert await asyncio.to_thread(ready_event.wait, 20)
                killed_worker.kill()
                await asyncio.to_thread(killed_worker.join, 10)
                assert not killed_worker.is_alive()
                assert killed_worker.exitcode not in (None, 0)
            finally:
                if killed_worker.is_alive():
                    killed_worker.kill()
                    await asyncio.to_thread(killed_worker.join, 10)
                killed_worker.close()

            interrupted = await jobs.get(task_id)
            assert interrupted is not None
            expected_interrupted_status = (
                "index_building" if kill_after_first_write
                else "index_building" if kill_after_replication
                else "index_validating" if kill_after_validation or kill_after_activation
                else "index_activated"
            )
            assert interrupted.status == expected_interrupted_status
            assert interrupted.replicated == (
                0 if kill_after_first_write else 1 if kill_after_replication else 2
            )
            assert interrupted.last_error_type is None
            if kill_after_pg_complete:
                assert interrupted.attempts == 1
                assert interrupted.worker_id is None and interrupted.lease_expires_at is None
                assert interrupted.completed_at is not None
            await vector.connect()
            assert await vector._client.exists(
                vector.prefix("memory", version) + "memory-1",
            ) == 1
            assert await vector.get_active_version(entity="memory") == (
                None
                if kill_after_first_write or kill_after_replication or kill_after_validation
                else version
            )
            if kill_after_replication:
                assert await vector._client.exists(
                    vector.prefix("memory", version) + "memory-2",
                ) == 1
            if (
                kill_after_replication or kill_after_validation
                or kill_after_activation or kill_after_pg_complete
            ):
                assert await vector.document_count(entity="memory", embedding_version=version) == 2
            assert len(await queue.pending()) == 1

            if not kill_after_pg_complete:
                await wait_for_lease_expiry()
            recovery_consumer = f"worker-{suffix}-recovered"
            recovery_worker = spawn.Process(
                target=_run_vector_rebuild_worker_process,
                args=(
                    suffix, version, stream, f"qa:test:{suffix}:workers",
                    settings.database.postgres_vector_rebuild_job_table,
                    recovery_consumer,
                ),
            )
            recovery_worker.start()
            try:
                await asyncio.to_thread(recovery_worker.join, 20)
                assert not recovery_worker.is_alive()
                assert recovery_worker.exitcode == 0
            finally:
                if recovery_worker.is_alive():
                    recovery_worker.kill()
                    await asyncio.to_thread(recovery_worker.join, 10)
                recovery_worker.close()
            assert await queue.pending() == []
        else:
            assert await worker.run_once() == 1

        job = await jobs.get(task_id)
        assert job is not None
        assert job.status == "index_activated"
        assert job.attempts == (
            1 if recovery_mode in {"complete", "worker_process_kill_after_pg_complete"} else 2
        )
        assert job.worker_id is None and job.lease_expires_at is None
        assert job.last_error_type is None
        assert job.dimension == 2
        assert job.source_count == 2 and job.replicated == 2
        assert job.active_index == index_name
        assert await vector.document_count(entity="memory", embedding_version=version) == 2
        assert await vector.get_active_version(entity="memory") == version
    finally:
        if vector._client is not None:
            await vector.deactivate_index(entity="memory")
            indexes = set(await vector._client.execute_command("FT._LIST"))
            if index_name.encode() in indexes or index_name in indexes:
                await vector._client.execute_command("FT.DROPINDEX", index_name, "DD")
            await vector.close()
        if queue._client is not None:
            await queue._client.delete(stream, f"{stream}:dead_letter")
        await queue.close()
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"DROP TABLE IF EXISTS {settings.database.postgres_task_outbox_table}"
                )
                cur.execute(
                    f"DROP TABLE IF EXISTS {settings.database.postgres_vector_rebuild_job_table}"
                )
            conn.commit()
