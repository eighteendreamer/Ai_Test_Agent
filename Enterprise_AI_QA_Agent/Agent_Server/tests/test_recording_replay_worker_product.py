"""Real PostgreSQL/Redis proof for the durable recording replay Worker."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import os
from urllib.parse import quote
from uuid import uuid4

import pytest
from redis.asyncio import Redis

from src.application.recorder.replay_executor import ReplayReport, ReplayStepResult
from src.application.recorder.replay_service import RECORDING_REPLAY_STREAM, RecordingReplayService
from src.infrastructure.recording_store import PostgresRecordingStore
from src.infrastructure.recording_replay_store import PostgresRecordingReplayStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.recording_replay_task_handler import RecordingReplayTaskHandler
from src.schemas.recording import RecorderEvent, RecordingReplayCommand, RecordingReplayRequest, RecordingSession, RecordingStatus
from test_execution_worker_cli import isolated_runtime


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(
    os.getenv("RUN_LIVE_RECORDING_REPLAY_WORKER") != "1",
    reason="requires isolated PostgreSQL and an existing Redis",
)]


class Projects:
    async def require_active(self, project_id):
        if project_id not in {"project-replay-worker", "project-replay-checkpoint"}:
            raise KeyError("project not found")

    async def get(self, project_id):
        return await self.require_active(project_id)


class Executor:
    calls = 0

    async def execute(self, *, recording_id, entry_url, events):
        type(self).calls += 1
        return ReplayReport(recording_id=recording_id, entry_url=entry_url,
            started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc))


class CrashAfterCheckpointExecutor:
    calls = 0

    async def execute_with_checkpoint(self, *, recording_id, entry_url, events,
                                      checkpoint, checkpoint_callback):
        type(self).calls += 1
        if type(self).calls == 1:
            await checkpoint_callback({
                "version": 1,
                "steps": {},
                "in_progress": {"seq": 0, "action": "click"},
            })
            raise asyncio.CancelledError()
        assert checkpoint and checkpoint["in_progress"] == {"seq": 0, "action": "click"}
        report = ReplayReport(recording_id=recording_id, entry_url=entry_url,
            started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc))
        report.steps = [ReplayStepResult(seq=0, action="click", status="failed",
                                         error="recovery_unknown_side_effect")]
        report.recovery_required = {
            "status": "required", "seq": 0, "action": "click",
            "reason": "recovery_unknown_side_effect", "policy": "stop_without_replay",
        }
        return report


@pytest.mark.asyncio
async def test_real_postgres_outbox_redis_worker_replay_is_recoverable_and_terminal_idempotent(tmp_path):
    shared_redis = os.getenv("QA_REPLAY_WORKER_SHARED_REDIS_URL", "redis://127.0.0.1:6379/15")
    stream = f"qa:test:{uuid4().hex}:recording_replay"
    async with isolated_runtime(tmp_path, redis_url=shared_redis) as (settings, _processes, _queue, _objects, _owned):
        settings.orchestration.redis_task_outbox_streams = stream
        recording_store = PostgresRecordingStore(settings)
        await recording_store.initialize()
        recording_id = str(uuid4())
        await recording_store.create_session(RecordingSession(
            id=recording_id, project_id="project-replay-worker", entry_url="https://example.test",
            status=RecordingStatus.active, created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc)))
        await recording_store.append_events(recording_id, [RecorderEvent(seq=0, type="page_scan")])
        await recording_store.update_status(recording_id, RecordingStatus.completed,
            ended_at=datetime.now(timezone.utc))

        replay_store = PostgresRecordingReplayStore(settings)
        await replay_store.initialize()
        outbox = PostgresTaskOutbox(settings)
        await outbox.initialize()
        Executor.calls = 0
        service = RecordingReplayService(recordings=recording_store, projects=Projects(), store=replay_store,
            executor_factory=Executor, dispatch_stream=stream)
        request = RecordingReplayRequest(request_id="worker-request", project_id="project-replay-worker")
        submitted = await service.run(recording_id, request)
        assert submitted.status == "running"

        queue = RedisTaskQueue(settings.database.redis_url, stream=stream,
            group=f"{settings.orchestration.redis_task_consumer_group}:recording_replay", socket_timeout_seconds=1)
        await queue.connect()
        try:
            assert await outbox.relay_once(queue, limit=1) == 1
            replay_store.lease_seconds = 0.05
            crashed_claim = await replay_store.claim("project-replay-worker",
                submitted.id, worker_id="crashed-before-execution")
            assert crashed_claim is not None
            await asyncio.sleep(0.12)
            worker = RedisTaskWorker(queue, consumer="replay-product-worker",
                handler=RecordingReplayTaskHandler(service, replay_store, worker_id="replay-product-worker"),
                block_ms=0, reclaim_idle_ms=100, task_timeout_seconds=30)
            assert await worker.run_once() == 1
            finished = (await replay_store.list(recording_id))[0]
            assert finished.status == "completed" and finished.report["summary"]["total"] == 0
            assert Executor.calls == 1

            await queue.enqueue(RecordingReplayCommand(task_id=submitted.id, replay_id=submitted.id,
                recording_id=recording_id, project_id="project-replay-worker").model_dump(mode="json"))
            assert await worker.run_once() == 1
            assert Executor.calls == 1
            assert (await replay_store.list(recording_id))[0].status == "completed"
        finally:
            await queue.close()
            async with Redis.from_url(shared_redis) as client:
                await client.delete(stream, stream + ":dead_letter")
    async with Redis.from_url(shared_redis) as client:
        assert not await client.exists(stream, stream + ":dead_letter")


@pytest.mark.skipif(os.getenv("RUN_LIVE_REPLAY") != "1", reason="requires local Chromium")
@pytest.mark.parametrize("action", ["scroll", "click"])
async def test_browser_worker_resumes_at_the_persisted_action_after_a_completed_prefix(tmp_path, monkeypatch, action):
    redis_url = os.environ["QA_REPLAY_WORKER_SHARED_REDIS_URL"]
    stream = f"qa:test:{uuid4().hex}:recording_replay"
    project = "project-replay-checkpoint"
    recording_id = str(uuid4())
    # The final field only exists after the real button click, without a network target.
    url = "data:text/html," + quote(
        """<button id="go" onclick="document.querySelector('input').id='confirmed'">OK</button><input>""")
    button = {"tag": "BUTTON", "locators": {"css": "#go"}}
    async with isolated_runtime(tmp_path, redis_url=redis_url) as (settings, *_):
        settings.orchestration.redis_task_outbox_streams = stream
        recordings = PostgresRecordingStore(settings)
        store = PostgresRecordingReplayStore(settings)
        outbox = PostgresTaskOutbox(settings)
        await recordings.initialize()
        await store.initialize()
        await outbox.initialize()
        await recordings.create_session(RecordingSession(id=recording_id, project_id=project, entry_url=url,
            status=RecordingStatus.active, created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
        await recordings.append_events(recording_id, [
            RecorderEvent(seq=0, type="scroll", value={"top": 0}),
            RecorderEvent(seq=2, type=action, target=button if action == "click" else None, value={"top": 0}),
            RecorderEvent(seq=3, type="click", target=button),
            RecorderEvent(seq=4, type="fill", target={"tag": "INPUT", "locators": {"css": "#confirmed"}}, value="ok"),
        ])
        await recordings.update_status(recording_id, RecordingStatus.completed, ended_at=datetime.now(timezone.utc))
        service = RecordingReplayService(recordings=recordings, projects=Projects(), store=store, dispatch_stream=stream)
        submitted = await service.run(recording_id, RecordingReplayRequest(request_id="browser-loss", project_id=project))
        queue = RedisTaskQueue(redis_url, stream=stream, group="replay-" + uuid4().hex, socket_timeout_seconds=1)
        await queue.connect()
        try:
            assert await outbox.relay_once(queue) == 1
            store.lease_seconds = 8
            first = await store.claim(project, submitted.id, worker_id="initial-browser")
            assert first is not None
            save = store.save_checkpoint

            async def interrupt_after_persist(claim, checkpoint):
                saved = await save(claim, checkpoint)
                if checkpoint["in_progress"] == {"seq": 2, "action": action}:
                    raise asyncio.CancelledError()
                return saved

            with monkeypatch.context() as fault:
                fault.setattr(store, "save_checkpoint", interrupt_after_persist)
                with pytest.raises(asyncio.CancelledError):
                    await service.execute_claim(first)
            original = await store.get_by_id(project, submitted.id)
            assert original.checkpoint["steps"]["0"]["status"] == "passed"
            assert original.checkpoint["in_progress"] == {"seq": 2, "action": action}
            await asyncio.sleep(8.1)
            worker = RedisTaskWorker(queue, consumer="replacement-browser",
                handler=RecordingReplayTaskHandler(service, store, worker_id="replacement-browser"),
                block_ms=0, reclaim_idle_ms=100, task_timeout_seconds=45)
            assert await worker.run_once() == 1
            finished = await store.get_by_id(project, submitted.id)
            assert finished.status == "completed", finished.error
            report = finished.report
            if action == "click":
                assert report["recovery_required"]["seq"] == 2
                assert report["recovery_required"]["reason"] == "recovery_unknown_side_effect"
                assert finished.checkpoint == original.checkpoint
                expected = [(0, "skipped"), (2, "failed")]
            else:
                assert "recovery_required" not in report, report.get("recovery_required")
                assert finished.checkpoint["in_progress"] is None
                assert finished.checkpoint["steps"]["2"]["status"] == "verified"
                expected = [(0, "skipped"), (2, "skipped"), (3, "passed"), (4, "passed")]
            assert [(step["seq"], step["status"]) for step in report["steps"]] == expected
            assert finished.checkpoint["steps"]["0"] == original.checkpoint["steps"]["0"]
            await queue.enqueue(RecordingReplayCommand(task_id=submitted.id, replay_id=submitted.id,
                recording_id=recording_id, project_id=project).model_dump(mode="json"))
            assert await worker.run_once() == 1 and not await queue.pending()
            assert await store.get_by_id(project, submitted.id) == finished
            assert await outbox.relay_once(queue) == 0
        finally:
            await queue.close()
            async with Redis.from_url(redis_url) as client:
                await client.delete(stream, stream + ":dead_letter")
                assert not await client.exists(stream, stream + ":dead_letter")


@pytest.mark.asyncio
async def test_real_postgres_checkpoint_stops_unknown_side_effect_after_attempt_loss(tmp_path):
    shared_redis = os.getenv("QA_REPLAY_WORKER_SHARED_REDIS_URL", "redis://127.0.0.1:6379/15")
    async with isolated_runtime(tmp_path, redis_url=shared_redis) as (settings, _processes, _queue, _objects, _owned):
        recording_store = PostgresRecordingStore(settings)
        await recording_store.initialize()
        recording_id = str(uuid4())
        await recording_store.create_session(RecordingSession(
            id=recording_id, project_id="project-replay-checkpoint", entry_url="https://example.test",
            status=RecordingStatus.active, created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc)))
        await recording_store.append_events(recording_id, [RecorderEvent(
            seq=0, type="click", target={"tag": "BUTTON", "locators": {"id": "save"}})])
        await recording_store.update_status(recording_id, RecordingStatus.completed,
            ended_at=datetime.now(timezone.utc))

        replay_store = PostgresRecordingReplayStore(settings)
        await replay_store.initialize()
        outbox = PostgresTaskOutbox(settings)
        await outbox.initialize()
        CrashAfterCheckpointExecutor.calls = 0
        service = RecordingReplayService(
            recordings=recording_store,
            projects=Projects(),
            store=replay_store,
            executor_factory=CrashAfterCheckpointExecutor,
            dispatch_stream=RECORDING_REPLAY_STREAM,
        )
        submitted = await service.run(recording_id, RecordingReplayRequest(
            request_id="checkpoint-loss", project_id="project-replay-checkpoint"))
        replay_store.lease_seconds = 0.05
        first_claim = await replay_store.claim("project-replay-checkpoint", submitted.id,
            worker_id="crashed-worker")
        assert first_claim is not None
        with pytest.raises(asyncio.CancelledError):
            await service.execute_claim(first_claim)
        await asyncio.sleep(0.12)

        second_claim = await replay_store.claim("project-replay-checkpoint", submitted.id,
            worker_id="recovery-worker")
        assert second_claim is not None
        finished = await service.execute_claim(second_claim)
        assert finished.status == "completed"
        assert finished.checkpoint["in_progress"] == {"seq": 0, "action": "click"}
        assert finished.report["recovery_required"]["policy"] == "stop_without_replay"
        assert finished.report["steps"] == [{
            "seq": 0, "action": "click", "strategy": "", "status": "failed",
            "error": "recovery_unknown_side_effect", "elapsed_ms": 0,
        }]
        assert CrashAfterCheckpointExecutor.calls == 2


@pytest.mark.skipif(os.getenv("RUN_LIVE_REPLAY") != "1", reason="requires local Chromium")
async def test_replay_cli_hard_kill_does_not_submit_a_lost_form(tmp_path, monkeypatch):
    """A durable fill receipt does not restore that field in a new Chromium context."""
    import json

    from src.infrastructure.postgres_runtime import postgres_connect
    from test_execution_worker_cli import child_environment
    from test_recording_replay_product import controlled_target

    redis_url = os.environ["QA_REPLAY_WORKER_SHARED_REDIS_URL"]
    stream = RECORDING_REPLAY_STREAM
    project, recording_id = "project-replay-checkpoint", str(uuid4())
    async with Redis.from_url(redis_url, decode_responses=True) as client, controlled_target() as (target, url):
        # The unmodified CLI uses a fixed stream. Never join an existing deployment.
        assert await client.dbsize() == 0, "replay CLI requires an empty isolated Redis DB"
        page = target.page

        def form():
            # Keep the first browser in an actual evaluate() after the successful fill.
            return page() + b"""<script>
                window.scrollTo = () => new Promise(() => {});
                document.getElementById('save-target').onclick = () => {
                    const request = new XMLHttpRequest();
                    request.open('POST', '/effect', false);
                    request.send(document.getElementById('business-key').value);
                };
            </script>"""

        monkeypatch.setattr(target, "page", form)
        async with isolated_runtime(tmp_path, redis_url=redis_url) as (settings, processes, *_):
            settings.orchestration.redis_task_outbox_streams += "," + stream
            processes.env = child_environment(settings)
            recordings = PostgresRecordingStore(settings)
            store = PostgresRecordingReplayStore(settings)
            outbox = PostgresTaskOutbox(settings)
            await recordings.initialize()
            await store.initialize()
            await outbox.initialize()
            await recordings.create_session(RecordingSession(id=recording_id, project_id=project, entry_url=url,
                status=RecordingStatus.active))
            await recordings.append_events(recording_id, [
                RecorderEvent(seq=0, type="fill", target={"tag": "INPUT", "locators": {"css": "#business-key"}},
                              value="recorded-order"),
                RecorderEvent(seq=2, type="scroll", value={"top": 0}),
                RecorderEvent(seq=3, type="click", target={"tag": "BUTTON", "locators": {"css": "#save-target"}}),
            ])
            await recordings.update_status(recording_id, RecordingStatus.completed, ended_at=datetime.now(timezone.utc))
            service = RecordingReplayService(recordings=recordings, projects=Projects(), store=store, dispatch_stream=stream)
            replay = await service.run(recording_id, RecordingReplayRequest(request_id="cold-form", project_id=project))
            group = settings.orchestration.redis_task_consumer_group + ":recording_replay"
            queue = RedisTaskQueue(redis_url, stream=stream, group=group)
            assert not await client.exists(stream, stream + ":dead_letter")
            await queue.connect()
            try:
                assert await outbox.relay_once(queue) == 1
                args = ("-m", "src.cli.run_recording_replay_worker", "--once", "--worker-id")
                first = processes.start("form-first", *args, "form-first")
                async with asyncio.timeout(65):
                    while True:
                        assert first.poll() is None, "first CLI exited before scroll, see form-first.stderr"
                        original = await store.get_by_id(project, replay.id)
                        if (original.checkpoint or {}).get("in_progress") == {"seq": 2, "action": "scroll"}:
                            break
                        await asyncio.sleep(.05)
                assert original.checkpoint["steps"]["0"]["status"] == "passed"
                assert target.counts() == {"loads": 1, "effects": 0}
                assert len(await queue.pending()) == 1
                first.kill()
                assert await processes.wait(first) != 0
                # Wait for the original lease on the DB clock, without editing the claim.
                with postgres_connect(settings) as connection, connection.cursor() as cursor:
                    cursor.execute(f"SELECT EXTRACT(EPOCH FROM lease_expires_at-clock_timestamp()) AS remaining "
                                   f"FROM {store._table} WHERE id=%s AND worker_id=%s AND attempt_no=1",
                                   (replay.id, "form-first"))
                    remaining = float(cursor.fetchone()["remaining"])
                await asyncio.sleep(max(0, remaining) + .2)
                second = processes.start("form-replacement", *args, "form-replacement")
                assert await processes.wait(second) == 0
                finished = await store.get_by_id(project, replay.id)
                assert finished.status == "completed", finished.error
                assert not await queue.pending() and await outbox.relay_once(queue) == 0
                assert target.counts() == {"loads": 2, "effects": 0}
                assert finished.checkpoint == original.checkpoint
                assert finished.report["recovery_required"] == {
                    "seq": 2, "action": "scroll", "policy": "stop_without_replay",
                    "status": "required", "reason": "recovery_context_unverified",
                }
                assert [step["seq"] for step in finished.report["steps"]] == [0, 2]
            finally:
                await processes.close()
                await queue.close()
                assert not await client.exists(stream + ":dead_letter")
                assert [row["name"] for row in await client.xinfo_groups(stream)] == [group]
                assert all(json.loads(row["payload"])["task_id"] == replay.id
                           for _, row in await client.xrange(stream))
                await client.delete(stream)
