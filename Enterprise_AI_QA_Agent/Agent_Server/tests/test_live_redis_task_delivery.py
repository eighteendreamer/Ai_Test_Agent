"""Real Redis/PG delivery faults on test-owned streams/tables only."""
import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import ResponseError

from src.core.config import get_settings
from src.core.request_context import get_request_context
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.redis_task_scripts import (
    QUARANTINE,
    TRANSFER,
    TRIM_ACKNOWLEDGED,
)
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.task_deferred import TaskDeferred
from src.schemas.run_dispatch import RunDispatchTask
from tests.live_postgres_config import LivePostgresTestConfig

pytestmark = pytest.mark.skipif(
    not LivePostgresTestConfig().run_live_postgres_tests,
    reason="set RUN_LIVE_POSTGRES_TESTS=1 for real Redis/PostgreSQL delivery faults",
)


@pytest_asyncio.fixture
async def queue():
    stream = f"qa:test:delivery:{uuid4().hex}"
    queue = RedisTaskQueue(get_settings().database.redis_url, stream=stream, group="test-workers")
    await queue.connect()
    try:
        yield queue
    finally:
        # Exact keys belong to this fixture, never flush or scan-delete business streams.
        await queue._client.delete(stream, f"{stream}:dead_letter")
        await queue.close()


def payload():
    return RunDispatchTask(task_id="task-test", request_id="req-test", trace_id="trace-test",
                           run_id="run-test", project_id="project-test", session_id="session-test").model_dump(mode="json")


def worker(queue, handler, **kwargs):
    return RedisTaskWorker(queue, consumer="worker-test", handler=handler, block_ms=0,
                           reclaim_idle_ms=60, retry_base_ms=25, retry_max_ms=100, **kwargs)


async def until_processed(worker):
    async def poll():
        while not await worker.run_once():
            await asyncio.sleep(.03)
    await asyncio.wait_for(poll(), timeout=3)


@pytest.mark.asyncio
async def test_v2_incompatible_poll_does_not_reset_bound_delivery_idle(queue, monkeypatch):
    from src.cli import run_agent_v2_worker as cli
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.schemas.framework_release import FrameworkReleaseReference
    from tests.test_agent_v2_worker_contract import binding, command

    old = FrameworkReleaseReference(archive_sha256="b" * 64, size_bytes=1234, source_revision="c" * 40)
    current = old.model_copy(update={"archive_sha256": "d" * 64})
    wire = command(binding(release_reference=old)).model_dump(mode="json")
    settings = get_settings().model_copy(deep=True)
    config = settings.orchestration
    config.agent_task_v2_stream, config.agent_task_v2_consumer_group = queue.stream, queue.group
    config.redis_task_block_ms, config.redis_task_reclaim_idle_ms = 0, 60
    calls = []

    class Dispatcher:
        def set_framework_capabilities(self, capabilities):
            self.capabilities = capabilities

        async def handle_v2(self, task, *, worker_id):
            calls.append((worker_id, task.message_id, task.payload))
            parsed = self.capabilities.require_command_format(task.payload)
            self.capabilities.require(parsed.runtime_binding, operation=parsed.operation)

    @asynccontextmanager
    async def lifespan(app):
        yield

    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "app", SimpleNamespace(router=SimpleNamespace(lifespan_context=lifespan),
        state=SimpleNamespace(agent_task_dispatcher=Dispatcher())))

    async def poll(worker_id, reference):
        capabilities = FrameworkWorkerCapabilities("a" * 64, True, release_reference=reference)
        monkeypatch.setattr(FrameworkWorkerCapabilities, "from_configuration", lambda config: capabilities)
        await cli._run(once=True, worker_id=worker_id)

    message_id = await queue.enqueue(wire)
    entries = await queue._client.xrange(queue.stream)
    await poll("current", current)
    first, = await queue.pending()
    assert first["consumer"] == "current" and first["times_delivered"] == 1
    await asyncio.sleep(.1)
    await poll("another-current", current)
    pending, = await queue.pending()
    assert (pending["consumer"], pending["times_delivered"]) == ("current", 1)
    assert pending["time_since_delivered"] >= config.redis_task_reclaim_idle_ms
    await poll("compatible", old)
    assert not await queue.pending()
    assert calls == [("current", message_id, wire), ("compatible", message_id, wire)]
    assert await queue._client.xrange(queue.stream) == entries
    assert await queue._client.xlen(queue.stream + ":dead_letter") == 0


@pytest.mark.asyncio
async def test_filtered_reclaim_pages_past_foreign_work_and_fences_concurrent_touch(queue, monkeypatch):
    reader = RedisTaskQueue(get_settings().database.redis_url, stream=queue.stream, group=queue.group,
        reclaim_filter=lambda item: item["task_id"] == "mine")
    await reader.connect()
    try:
        foreign = [await queue.enqueue({"task_id": "other"}) for _ in range(11)]
        mine = await queue.enqueue({"task_id": "mine"})
        *_, original = await queue.consume(consumer="owner", count=12, block_ms=0)
        assert original.message_id == mine
        await asyncio.sleep(.15)
        claim = reader._client.xclaim
        touched = []

        async def touch_before_claim(stream, group, consumer, idle, ids):
            assert ids == [mine] and idle == 100
            assert await queue.touch(original, consumer="owner")
            touched.append(mine)
            return await claim(stream, group, consumer, idle, ids)

        with monkeypatch.context() as patch:
            patch.setattr(reader._client, "xclaim", touch_before_claim)
            for _ in range(2):
                assert not await reader.reclaim(consumer="reader", count=1, min_idle_ms=100)
        rows = await queue.pending()
        assert [row["message_id"] for row in rows] == [*foreign, mine]
        assert all(row["consumer"] == "owner" and row["times_delivered"] == 1 for row in rows)
        assert touched == [mine]
        await asyncio.sleep(.15)
        await until_processed(RedisTaskWorker(reader, consumer="reader", handler=lambda task: asyncio.sleep(0),
            block_ms=0, reclaim_idle_ms=100))
        assert [row["message_id"] for row in await queue.pending()] == foreign
    finally:
        await reader.close()


@pytest.mark.asyncio
async def test_atomic_dead_letter_failure_and_owner_fencing(queue):
    message_id = await queue.enqueue(payload())
    task = (await queue.consume(consumer="original", block_ms=0))[0]
    destination = f"{queue.stream}:dead_letter"
    await queue._client.set(destination, "wrong-type-for-fault-test")
    with pytest.raises(ResponseError, match="WRONGTYPE"):
        await queue.transfer(task, consumer="original", retry_count=3, dead_letter_reason="RuntimeError")
    assert (await queue.pending())[0]["message_id"] == message_id
    await queue._client.delete(destination)
    await queue._client.xclaim(queue.stream, queue.group, "new-owner", 0, [message_id], justid=True)
    assert await queue.ack_owned(task, consumer="original") == 0
    assert await queue.transfer(task, consumer="original", retry_count=1) is None
    successor = await queue.transfer(task, consumer="new-owner", retry_count=3, dead_letter_reason="RuntimeError")
    assert successor and not await queue.pending()
    assert await queue.transfer(task, consumer="new-owner", retry_count=3, dead_letter_reason="RuntimeError") is None
    assert await queue._client.xlen(destination) == 1


@pytest.mark.asyncio
async def test_publish_reply_loss_does_not_drop_or_duplicate_retry(queue):
    original_payload = payload()
    await queue.enqueue(original_payload)
    received = []
    async def handler(task):
        RunDispatchTask.model_validate(task.payload)
        assert task.payload == original_payload
        received.append(task.retry_count)
        if task.retry_count == 0:
            raise RuntimeError("first delivery failed")

    current = worker(queue, handler)
    real_eval = queue._client.eval
    async def lost_response(script, *args):
        result = await real_eval(script, *args)
        if script == TRANSFER:
            raise RedisConnectionError("reply lost after Redis committed transfer")
        return result
    queue._client.eval = lost_response
    with pytest.raises(RedisConnectionError):
        await current.run_once()
    queue._client.eval = real_eval
    assert await queue._client.xlen(queue.stream) == 2
    await until_processed(current)
    assert received == [0, 1]
    assert not await queue.pending()


@pytest.mark.asyncio
async def test_not_before_and_abandoned_pending_recovery(queue):
    await queue.enqueue(payload())
    task = (await queue.consume(consumer="abandoned", block_ms=0))[0]
    successor = await queue.transfer(task, consumer="abandoned", retry_count=1, delay_ms=250)
    scheduled = (await queue.consume(consumer="abandoned", block_ms=0))[0]
    assert scheduled.message_id == successor
    assert not await queue.ready(scheduled, consumer="abandoned")
    calls = []
    async def handler(task):
        calls.append(task.retry_count)
    await asyncio.sleep(.26)
    await until_processed(worker(queue, handler))
    assert calls == [1] and not await queue.pending()


@pytest.mark.asyncio
async def test_running_delivery_heartbeat_prevents_reclaim(queue):
    await queue.enqueue(payload())
    started, release = asyncio.Event(), asyncio.Event()
    async def handler(task):
        started.set()
        await release.wait()
    current = RedisTaskWorker(queue, consumer="active", handler=handler, reclaim_idle_ms=300, block_ms=0)
    running = asyncio.create_task(current.run_once())
    try:
        await asyncio.wait_for(started.wait(), 2)
        for _ in range(5):
            await asyncio.sleep(.1)
            assert await queue.reclaim(consumer="rival", min_idle_ms=300) == []
        release.set()
        assert await running == 1
        assert not await queue.pending()
    finally:
        release.set()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["deadline", "deferred", "reported_timeout"])
@pytest.mark.parametrize("max_retries", [0, 3])
async def test_worker_deadline_preserves_unknown_delivery_but_reported_failure_transfers(queue, outcome, max_retries):
    message_id = await queue.enqueue(payload())
    entries = await queue._client.xrange(queue.stream)
    received = []
    async def handler(task):
        received.append(task)
        if outcome == "deferred":
            raise TaskDeferred("waiting for resources")
        if outcome == "reported_timeout":
            raise TimeoutError("handler reported failure")
        await asyncio.Event().wait()
    assert await worker(queue, handler, max_retries=max_retries, task_timeout_seconds=.03).run_once() == 0
    assert len(received) == 1 and received[0].message_id == message_id and received[0].retry_count == 0
    pending = await queue.pending()
    destination = f"{queue.stream}:dead_letter"
    if outcome != "reported_timeout":
        assert len(pending) == 1 and pending[0]["message_id"] == message_id
        assert pending[0]["consumer"] == "worker-test"
        assert await queue._client.xrange(queue.stream) == entries
        assert await queue._client.xlen(destination) == 0
    else:
        assert not pending
        assert await queue._client.xlen(destination) == int(max_retries == 0)
        assert await queue._client.xlen(queue.stream) == (1 if max_retries == 0 else 2)
        if max_retries:
            successor, = await queue.consume(consumer="reported-failure-reader", block_ms=0)
            assert successor.message_id != message_id and successor.retry_count == 1
            assert successor.payload == received[0].payload


@pytest.mark.asyncio
async def test_worker_stops_execution_after_ownership_loss(queue, caplog):
    message_id = await queue.enqueue(payload())
    started, cancelled = asyncio.Event(), asyncio.Event()
    async def handler(task):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()
    current = worker(queue, handler)
    running = asyncio.create_task(current.run_once())
    try:
        await asyncio.wait_for(started.wait(), 2)
        await queue._client.xclaim(queue.stream, queue.group, "replacement", 0, [message_id], justid=True)
        assert await asyncio.wait_for(running, 2) == 0
        assert cancelled.is_set()
        pending = await queue.pending()
        owned = [item for item in pending if item["message_id"] == message_id]
        assert len(owned) == 1 and owned[0]["consumer"] == "replacement"
        records = [record for record in caplog.records if record.message == "redis_task_heartbeat_failed"]
        assert len(records) == 1
        assert records[0].heartbeat_failure_reason == "owner_changed" and records[0].error_type == "DeliveryOwnershipLost"
        assert records[0].delivery_message_id == message_id and records[0].worker_id == "worker-test"
        assert records[0].delivery_stream == queue.stream and records[0].reclaim_idle_ms == 60
    finally:
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_heartbeat_reply_loss_keeps_original_pending_and_safe_timing_evidence(queue, caplog):
    message_id = await queue.enqueue(payload())
    entries = await queue._client.xrange(queue.stream)
    entered, cancelled = asyncio.Event(), asyncio.Event()
    real_touch = queue.touch
    touches = 0

    async def lose_second_touch_reply(task, **kwargs):
        nonlocal touches
        await entered.wait()
        assert await real_touch(task, **kwargs)
        touches += 1
        if touches == 2:
            raise RedisConnectionError("private-heartbeat-reply-loss-probe")
        return True

    async def handler(task):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    queue.touch = lose_second_touch_reply
    running = asyncio.create_task(worker(queue, handler, max_retries=0).run_once())
    try:
        assert await asyncio.wait_for(running, 2) == 0
        assert cancelled.is_set() and touches == 2
        pending = await queue.pending()
        assert len(pending) == 1 and pending[0]["message_id"] == message_id
        assert pending[0]["consumer"] == "worker-test"
        assert await queue._client.xrange(queue.stream) == entries
        assert await queue._client.xlen(f"{queue.stream}:dead_letter") == 0
        records = [record for record in caplog.records if record.message == "redis_task_heartbeat_failed"]
        assert len(records) == 1
        record = records[0]
        assert record.heartbeat_failure_reason == "transport_unavailable" and record.error_type == "ConnectionError"
        assert record.heartbeat_operation == "touch" and record.successful_touches == 1
        assert record.delivery_message_id == message_id and record.worker_id == "worker-test"
        assert record.delivery_stream == queue.stream and record.reclaim_idle_ms == 60
        assert record.heartbeat_seconds >= record.since_last_touch_seconds >= record.touch_seconds >= 0
        assert not any("private-" in str(value) for value in record.__dict__.values())
        assert "private-" not in caplog.text
    finally:
        queue.touch = real_touch
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_retry_after_database_commit_preserves_one_durable_result(queue):
    settings = get_settings()
    table = f"test_delivery_{uuid4().hex[:12]}"
    with postgres_connect(settings) as conn:
        with conn.cursor() as cur:
            cur.execute(f"CREATE TABLE {table} (task_id TEXT PRIMARY KEY, outcome TEXT NOT NULL)")
    seen = []
    async def handler(task):
        command = RunDispatchTask.model_validate(task.payload)
        context = get_request_context()
        assert context.session_id == command.session_id and context.worker_id == "worker-test"
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(f"INSERT INTO {table} VALUES (%s, %s) ON CONFLICT DO NOTHING", (command.task_id, "completed"))
        seen.append(task.retry_count)
        if task.retry_count == 0:
            raise RuntimeError("simulated process failure after durable commit, before ACK")
    try:
        await queue.enqueue(payload())
        current = worker(queue, handler)
        await current.run_once()
        await until_processed(current)
        assert seen == [0, 1] and not await queue.pending()
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS total FROM {table}")
                assert cur.fetchone()["total"] == 1
        print("delivery_pg_commit=verified retry_envelope=valid durable_result_count=1")
    finally:
        with postgres_connect(settings) as conn:
            with conn.cursor() as cur:
                cur.execute(f"DROP TABLE {table}")


@pytest.mark.parametrize("delivery", ["consume", "reclaim", "filtered_reclaim"])
@pytest.mark.parametrize("bad_fields, reason", [
    ({"unexpected": "preserve-this-field"}, "missing_payload"),
    ({"payload": "{broken-private-body"}, "invalid_json"),
    ({"payload": "[]"}, "payload_not_object"),
    ({"payload": '{"task_id":"bad"}', "retry_count": "invalid"}, "invalid_delivery_metadata"),
    ({"payload": '{"task_id":"bad"}', "not_before_ms": "invalid"}, "invalid_delivery_metadata"),
])
@pytest.mark.asyncio
async def test_malformed_delivery_does_not_stop_valid_batch(queue, delivery, bad_fields, reason, caplog):
    """P1-68: inject a bad Redis entry between two real worker deliveries."""
    await queue.enqueue({"task_id": "before"})
    bad_id = await queue._client.xadd(queue.stream, bad_fields)
    await queue.enqueue({"task_id": "after"})
    if delivery == "filtered_reclaim":
        queue._reclaim_filter = lambda item: item["task_id"] in {"before", "after"}
    if delivery != "consume":
        await queue._client.xreadgroup(queue.group, "abandoned", {queue.stream: ">"}, count=3)
        await asyncio.sleep(.02)
    handled = []

    async def handler(task):
        handled.append(task.payload["task_id"])

    current = RedisTaskWorker(queue, consumer="worker-test", handler=handler,
                              batch_size=3, block_ms=0, reclaim_idle_ms=1)
    assert await current.run_once() == 2
    assert handled == ["before", "after"]
    assert not await queue.pending()
    letters = await queue._client.xrange(f"{queue.stream}:dead_letter")
    assert len(letters) == 1
    archived = json.loads(letters[0][1]["payload"])
    assert archived["source_message_id"] == bad_id
    assert archived["source_group"] == queue.group
    assert archived["dead_letter_reason"] == reason
    raw_fields = archived["source_fields"]
    assert dict(zip(raw_fields[::2], raw_fields[1::2])) == bad_fields
    assert "broken-private-body" not in caplog.text
    assert "preserve-this-field" not in caplog.text


@pytest.mark.asyncio
async def test_quarantine_archive_failure_retains_entire_batch_for_recovery(queue):
    before = await queue.enqueue({"task_id": "before"})
    bad_id = await queue._client.xadd(queue.stream, {"unexpected": "bad"})
    after = await queue.enqueue({"task_id": "after"})
    destination = f"{queue.stream}:dead_letter"
    await queue._client.set(destination, "wrong-type-for-fault-test")
    with pytest.raises(ResponseError, match="WRONGTYPE"):
        await queue.consume(consumer="original", count=3, block_ms=0)
    assert {row["message_id"] for row in await queue.pending()} == {before, bad_id, after}
    await queue._client.delete(destination)
    await asyncio.sleep(.02)
    handled = []

    async def handler(task):
        handled.append(task.payload["task_id"])

    current = RedisTaskWorker(queue, consumer="replacement", handler=handler,
                              batch_size=3, block_ms=0, reclaim_idle_ms=1)
    assert await current.run_once() == 2
    assert handled == ["before", "after"] and not await queue.pending()
    assert await queue._client.xlen(destination) == 1


@pytest.mark.asyncio
async def test_quarantine_reply_loss_preserves_valid_deliveries_without_duplicate_archive(queue):
    before = await queue.enqueue({"task_id": "before"})
    await queue._client.xadd(queue.stream, {"payload": "{broken"})
    after = await queue.enqueue({"task_id": "after"})
    real_eval = queue._client.eval

    async def lose_quarantine_reply(script, *args):
        result = await real_eval(script, *args)
        if script == QUARANTINE:
            raise RedisConnectionError("reply lost after archive committed")
        return result

    queue._client.eval = lose_quarantine_reply
    try:
        with pytest.raises(RedisConnectionError):
            await queue.consume(consumer="original", count=3, block_ms=0)
    finally:
        queue._client.eval = real_eval
    assert {row["message_id"] for row in await queue.pending()} == {before, after}
    await asyncio.sleep(.02)
    tasks = await queue.reclaim(consumer="replacement", count=3, min_idle_ms=1)
    assert [task.payload["task_id"] for task in tasks] == ["before", "after"]
    for task in tasks:
        assert await queue.ack_owned(task, consumer="replacement") == 1
    assert not await queue.pending()
    assert await queue._client.xlen(f"{queue.stream}:dead_letter") == 1


@pytest.mark.asyncio
async def test_quarantine_checks_current_owner_and_does_not_archive_twice(queue):
    bad_id = await queue._client.xadd(queue.stream, {"payload": "null"})
    real_eval = queue._client.eval

    async def steal_before_quarantine(script, *args):
        if script == QUARANTINE:
            await queue._client.xclaim(queue.stream, queue.group, "replacement", 0, [bad_id], justid=True)
        return await real_eval(script, *args)

    queue._client.eval = steal_before_quarantine
    try:
        assert await queue.consume(consumer="original", block_ms=0) == []
    finally:
        queue._client.eval = real_eval
    assert (await queue.pending())[0]["consumer"] == "replacement"
    assert await queue._client.xlen(f"{queue.stream}:dead_letter") == 0
    assert await queue.consume(consumer="replacement", stream_id="0", block_ms=0) == []
    assert not await queue.pending()
    assert await queue._client.xlen(f"{queue.stream}:dead_letter") == 1
    assert await queue._quarantine(bad_id, consumer="replacement", reason="payload_not_object") is None
    assert await queue._client.xlen(f"{queue.stream}:dead_letter") == 1


@pytest.mark.asyncio
async def test_deleted_pending_body_is_archived_as_missing_before_ack(queue):
    message_id = await queue.enqueue({"task_id": "deleted-by-fault-test"})
    await queue.consume(consumer="original", block_ms=0)
    await queue._client.xdel(queue.stream, message_id)
    assert await queue.consume(consumer="original", stream_id="0", block_ms=0) == []
    assert not await queue.pending()
    letters = await queue._client.xrange(f"{queue.stream}:dead_letter")
    assert len(letters) == 1
    archived = json.loads(letters[0][1]["payload"])
    assert archived["source_message_id"] == message_id
    assert archived["source_entry_missing"] is True


@pytest.mark.asyncio
async def test_idle_poll_recycles_old_acknowledged_history_without_losing_unread_tail(queue):
    seconds, _micros = await queue._client.time()
    old_ms = (seconds - 2 * 86400) * 1000
    old_ids = [await queue._client.xadd(queue.stream, {"payload": '{"task_id":"old"}'},
                                      id=f"{old_ms}-{index}") for index in range(200)]
    unread = await queue.enqueue({"task_id": "unread"})
    tasks = await queue.consume(consumer="worker", count=200, block_ms=0)
    for task in tasks:
        assert await queue.ack_owned(task, consumer="worker") == 1
    assert await queue._client.xlen(queue.stream) == 201  # XACK alone retains bodies.
    queue._next_retention_at = 0  # Make the regular queue maintenance interval due.
    tail = await queue.consume(consumer="worker", block_ms=0)
    assert [task.message_id for task in tail] == [unread]
    assert [message_id for message_id, _fields in await queue._client.xrange(queue.stream)] == [old_ids[-1], unread]


async def old_deliveries(queue, *, count=6, first_sequence=0):
    seconds, _micros = await queue._client.time()
    old_ms = (seconds - 2 * 86400) * 1000
    return [await queue._client.xadd(queue.stream, {"payload": '{"task_id":"old"}'},
                                    id=f"{old_ms}-{first_sequence + index}") for index in range(count)]


@pytest.mark.asyncio
async def test_retention_respects_every_groups_unread_and_pending_boundary(queue):
    ids = await old_deliveries(queue)
    tail = await queue.enqueue({"task_id": "fresh"})
    tasks = await queue.consume(consumer="fast", count=6, block_ms=0)
    for task in tasks:
        await queue.ack_owned(task, consumer="fast")
    slow_group = "slow-workers"
    await queue._client.xgroup_create(queue.stream, slow_group, id="0")
    assert await queue.trim_acknowledged() == 0
    slow_rows = await queue._client.xreadgroup(slow_group, "slow", {queue.stream: ">"}, count=4)
    assert [row[0] for row in slow_rows[0][1]] == ids[:4]
    await queue._client.xack(queue.stream, slow_group, ids[0], ids[1], ids[3])
    assert await queue.trim_acknowledged() == 2
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == [*ids[2:], tail]
    pending = await queue._client.xreadgroup(slow_group, "slow", {queue.stream: "0"})
    assert pending[0][1][0] == (ids[2], {"payload": '{"task_id":"old"}'})
    await queue._client.xack(queue.stream, slow_group, ids[2])
    rest = await queue._client.xreadgroup(slow_group, "slow", {queue.stream: ">"}, count=2)
    assert [row[0] for row in rest[0][1]] == ids[4:]
    await queue._client.xack(queue.stream, slow_group, *ids[4:])
    assert await queue.trim_acknowledged() == 3
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == [ids[-1], tail]


@pytest.mark.asyncio
async def test_retention_limits_each_batch_and_preserves_fresh_and_dead_letter_entries(queue):
    ids = await old_deliveries(queue, count=10)
    tail = await queue.enqueue({"task_id": "fresh"})
    letter = await queue.dead_letter({"task_id": "evidence"}, reason="retain_for_operator")
    tasks = await queue.consume(consumer="worker", count=10, block_ms=0)
    for task in tasks:
        await queue.ack_owned(task, consumer="worker")
    queue._retention_batch_size = 3
    assert [await queue.trim_acknowledged() for _ in range(4)] == [3, 3, 3, 0]
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == [ids[-1], tail]
    assert (await queue._client.xrange(f"{queue.stream}:dead_letter"))[0][0] == letter
    assert await queue.ack_owned((await queue.consume(consumer="worker", block_ms=0))[0], consumer="worker") == 1
    assert await queue.trim_acknowledged() == 1  # The older boundary can now be released.
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == [tail]


@pytest.mark.asyncio
async def test_retention_preserves_pending_and_compares_large_id_sequences_exactly(queue):
    ids = await old_deliveries(queue, count=4, first_sequence=9007199254740992)
    tasks = await queue.consume(consumer="worker", count=4, block_ms=0)
    for task in [tasks[0], tasks[2], tasks[3]]:
        await queue.ack_owned(task, consumer="worker")
    assert await queue.trim_acknowledged() == 1
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == ids[1:]
    assert (await queue.consume(consumer="worker", stream_id="0", block_ms=0))[0].message_id == ids[1]
    await queue.ack_owned(tasks[1], consumer="worker")
    assert await queue.trim_acknowledged() == 2
    assert (await queue._client.xrange(queue.stream))[0][0] == ids[-1]


@pytest.mark.asyncio
async def test_retention_rechecks_new_group_in_the_same_redis_operation(queue):
    ids = await old_deliveries(queue)
    tasks = await queue.consume(consumer="worker", count=6, block_ms=0)
    for task in tasks:
        await queue.ack_owned(task, consumer="worker")
    real_eval = queue._client.eval
    async def add_group_before_script(script, *args):
        if script == TRIM_ACKNOWLEDGED:
            await queue._client.xgroup_create(queue.stream, "new-workers", id="0")
        return await real_eval(script, *args)

    queue._client.eval = add_group_before_script
    try:
        assert await queue.trim_acknowledged() == 0
    finally:
        queue._client.eval = real_eval
    assert [row[0] for row in await queue._client.xrange(queue.stream)] == ids


@pytest.mark.asyncio
async def test_formal_outbox_publisher_does_not_create_phantom_consumer_groups(queue, monkeypatch):
    from src.cli import run_task_outbox_relay as relay_module

    streams = (f"{queue.stream}:publisher:a", f"{queue.stream}:publisher:b")
    settings = get_settings()
    orchestration = settings.orchestration.model_copy(update={
        "redis_task_stream": streams[0], "agent_task_stream": streams[0],
        "redis_task_outbox_streams": streams[1],
    })
    isolated = settings.model_copy(update={"orchestration": orchestration})

    class EmptyOutbox:
        def __init__(self, settings):
            pass

        async def initialize(self):
            pass

        async def relay_once(self, primary_queue, *, limit, queue_for_stream):
            for stream in streams:
                await queue_for_stream(stream).enqueue({"task_id": "isolated-publish"})
            return 2

    monkeypatch.setattr(relay_module, "get_settings", lambda: isolated)
    monkeypatch.setattr(relay_module, "PostgresTaskOutbox", EmptyOutbox)
    try:
        await relay_module._run(once=True, batch_size=2)
        for stream in streams:
            assert await queue._client.xlen(stream) == 1
            assert await queue._client.xinfo_groups(stream) == []
    finally:
        await queue._client.delete(*streams)


@pytest.mark.asyncio
async def test_retention_preserves_old_delayed_delivery_until_it_is_committed(queue):
    seconds, _micros = await queue._client.time()
    old_ms = (seconds - 2 * 86400) * 1000
    message_id = await queue._client.xadd(queue.stream, {
        "payload": '{"task_id":"delayed"}', "not_before_ms": str((seconds + 3600) * 1000),
    }, id=f"{old_ms}-0")
    await queue._client.xadd(queue.stream, {"payload": '{"task_id":"completed"}'}, id=f"{old_ms}-1")
    tasks = await queue.consume(consumer="worker", count=2, block_ms=0)
    assert not await queue.ready(tasks[0], consumer="worker")
    await queue.ack_owned(tasks[1], consumer="worker")
    assert await queue.trim_acknowledged() == 0
    reclaimed = await queue.reclaim(consumer="replacement", min_idle_ms=1)
    if not reclaimed:
        await asyncio.sleep(.02)
        reclaimed = await queue.reclaim(consumer="replacement", min_idle_ms=1)
    assert reclaimed[0].message_id == message_id
    assert not await queue.ready(reclaimed[0], consumer="replacement")
    assert (await queue._client.xrange(queue.stream))[0][1]["not_before_ms"] == str((seconds + 3600) * 1000)


@pytest.mark.asyncio
async def test_retention_keeps_unread_stream_without_groups_and_disabled_history(queue):
    stream = f"{queue.stream}:ungrouped"
    seconds, _micros = await queue._client.time()
    old_id = f"{(seconds - 2 * 86400) * 1000}-0"
    producer = RedisTaskQueue(get_settings().database.redis_url, stream=stream, group="unused", client=queue._client)
    try:
        await queue._client.xadd(stream, {"payload": '{"task_id":"unread"}'}, id=old_id)
        assert await producer.trim_acknowledged() == 0
        assert (await queue._client.xrange(stream))[0][0] == old_id
        tasks = await queue.consume(consumer="worker", block_ms=0)  # no task in the primary stream
        assert tasks == []
        ids = await old_deliveries(queue)
        tasks = await queue.consume(consumer="worker", count=6, block_ms=0)
        for task in tasks:
            await queue.ack_owned(task, consumer="worker")
        queue._retention_seconds = 0
        assert await queue.trim_acknowledged() == 0
        assert [row[0] for row in await queue._client.xrange(queue.stream)] == ids
    finally:
        await queue._client.delete(stream)
