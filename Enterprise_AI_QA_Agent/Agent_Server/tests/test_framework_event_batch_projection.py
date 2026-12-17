"""A returned event collection shares one locked original, not cached authority."""
from copy import deepcopy
from datetime import timedelta
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.store import InMemorySessionStore, ContinuationLeaseLostError
from src.schemas.session import ExecutionEvent
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_result import projected_case
from tests.test_controlled_case_projection_parts import checkpoint, write, save_snapshot
from tests.test_controlled_case_finalization import finalize
from tests.test_controlled_case_approval_runtime import expire_lease


@pytest.mark.asyncio
async def test_saved_runtime_events_are_projected_with_one_original_read(projected_case, monkeypatch):
    p = projected_case
    events = list(p.result.result_asset.runtime_result.events)
    assert len(events) > 1
    original_rows = await p.s.h.store.list_events(p.s.session.id)
    resolve, reads = ControlledCaseResultReader.original_input_in_transaction, []

    def observed(self, *args, **kwargs):
        reads.append(True)
        return resolve(self, *args, **kwargs)

    monkeypatch.setattr(ControlledCaseResultReader, "original_input_in_transaction", observed)
    await p.s.h.store.append_projected_events(p.s.session.id, events,
        framework_projection=write(p), turn_lease_token=p.h.task.lease_token)
    assert reads == [True]
    receipts = checkpoint(p).checkpoint_payload["projection_receipts"]["event_projection_commits"]
    assert set(receipts["event_hashes"]) == {event.id for event in events}
    assert await p.s.h.store.list_events(p.s.session.id) == original_rows
    before = database_digest(p.s)
    reads.clear()
    await p.s.h.store.append_projected_events(p.s.session.id, deepcopy(events),
        framework_projection=write(p), turn_lease_token=p.h.task.lease_token)
    assert reads == [True] and database_digest(p.s) == before
    assert len(p.requests) == 2 and len(p.effects) == 1
    assert (await p.s.h.tasks.get(p.h.task.id)).status == "running"
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id is None


@pytest.mark.asyncio
async def test_one_event_collection_writes_its_retained_checkpoint_once(projected_case, monkeypatch, caplog):
    # §619's actual final approval returned 18 events. Per-event checkpoint
    # rewrites held the dual-owner rows while renewal repeatedly hit the lock
    # timeout, until the original RunItem lease expired before settlement.
    p = projected_case
    import json
    import logging
    from src.core.log_format import ContextFormatter

    caplog.set_level(logging.INFO, logger="src.runtime.postgres_session_store")
    events = list(p.result.result_asset.runtime_result.events)
    assert len(events) > 1
    before = checkpoint(p)
    store_type = type(p.s.d.runs)
    original = store_type._write_attempt
    writes = []

    def observed(self, cur, attempt):
        writes.append(attempt)
        return original(self, cur, attempt)

    monkeypatch.setattr(store_type, "_write_attempt", observed)
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert len(writes) == 1
    after = checkpoint(p)
    assert after.checkpoint_at == before.checkpoint_at
    assert after.checkpoint_payload["admission"] == before.checkpoint_payload["admission"]
    assert after.checkpoint_payload["runtime_result_asset"] == before.checkpoint_payload["runtime_result_asset"]
    assert set(after.checkpoint_payload["projection_receipts"]["event_projection_commits"]["event_hashes"]) == {
        event.id for event in events}
    assert len(p.requests) == 2 and len(p.effects) == 1
    saved, = [record for record in caplog.records if record.getMessage() == "framework_event_batch_projection_saved"]
    diagnostics = json.loads(ContextFormatter("%(message)s").format(saved).split(" diagnostics=", 1)[1])
    assert diagnostics["event_count"] == len(events) and diagnostics["receipt_write_count"] == len(writes) == 1


@pytest.mark.asyncio
async def test_finalization_event_collection_writes_one_receipt_inside_original_transaction(projected_case, monkeypatch, caplog):
    # §1046's original 503 query reached native terminal, then finalization
    # held owner rows across repeated event receipts until its lease expired.
    # Exercise that same finalizer with real originals, without clock/lease edits.
    import src.runtime.framework_application_projection as commits
    import logging

    p = projected_case
    caplog.set_level(logging.INFO, logger="src.runtime.postgres_session_store")
    original_save = p.s.h.store._save_session_with_events_sync
    original_receipt = commits.save_event_projection_commits
    current, collections, receipts, reads = [], [], [], []
    resolve = ControlledCaseResultReader.original_input_in_transaction

    def read_original(self, cur, *args, **kwargs):
        if current:
            reads.append(cur)
        return resolve(self, cur, *args, **kwargs)

    def save(session, events, *args, **kwargs):
        collections.append(list(events))
        current.append(True)
        try:
            return original_save(session, events, *args, **kwargs)
        finally:
            current.pop()

    def record(cur, settings, projection, stage, receipt):
        if current:
            receipts.append((cur, receipt))
        return original_receipt(cur, settings, projection, stage, receipt)

    monkeypatch.setattr(ControlledCaseResultReader, "original_input_in_transaction", read_original)
    monkeypatch.setattr(p.s.h.store, "_save_session_with_events_sync", save)
    monkeypatch.setattr(commits, "save_event_projection_commits", record)
    await finalize(p)
    assert len(collections) == 1 and len(collections[0]) > 1
    assert len(receipts) == 1, "Finalization must use the same atomic collection receipt as runtime events"
    assert reads == [receipts[0][0]], "Finalization must use one locked source on the receipt cursor"
    logged, = [row for row in caplog.records if row.getMessage() == "framework_finalization_event_batch_committed"]
    assert logged.receipt_write_count == 1 and logged.event_count == len(collections[0])
    expected = {event.id for event in collections[0]}
    assert expected <= receipts[0][1].event_hashes.keys()
    parts = checkpoint(p).checkpoint_payload["projection_receipts"]
    assert expected <= parts["event_projection_commits"]["event_hashes"].keys()
    assert expected <= parts["application_projection_commit"]["event_hashes"].keys()
    assert checkpoint(p).checkpoint_payload["runtime_result_asset"] == p.result.result_asset.model_dump(mode="json")
    assert len(p.requests) == 2 and len(p.effects) == 1
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id is None


@pytest.mark.asyncio
async def test_finalization_does_not_restore_an_attempt_changed_after_message_precheck(projected_case, monkeypatch):
    p = projected_case
    save = p.s.h.store._save_session_in_transaction

    def change_parts(cur, *args, **kwargs):
        result = save(cur, *args, **kwargs)
        attempt = p.s.d.runs._get_attempt_by_id(cur, p.s.attempt.id)
        parts = attempt.checkpoint_payload["projection_receipts"]
        assert parts.pop("snapshot_projection_commit")
        p.s.d.runs._write_attempt(cur, attempt)
        return result

    with monkeypatch.context() as patch:
        patch.setattr(p.s.h.store, "_save_session_in_transaction", change_parts)
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="projection source changed"):
            await finalize(p)
    parts = checkpoint(p).checkpoint_payload["projection_receipts"]
    assert parts["snapshot_projection_commit"] and "application_projection_commit" not in parts
    await finalize(p)
    assert checkpoint(p).checkpoint_payload["projection_receipts"]["application_projection_commit"]
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["payload", "session", "timestamp", "correlation"])
async def test_changed_last_event_rolls_back_every_receipt(projected_case, changed, caplog):
    p = projected_case
    events = deepcopy(list(p.result.result_asset.runtime_result.events))
    last = events[-1]
    updates = {"payload": {"payload": {**last.payload, "foreign": True}},
        "session": {"session_id": "foreign-session"},
        "timestamp": {"timestamp": last.timestamp + timedelta(microseconds=1)},
        "correlation": {"worker_id": "foreign-worker"}}[changed]
    events[-1] = last.model_copy(update=updates)
    before = database_digest(p.s)
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert database_digest(p.s) == before
    assert "event_projection_commits" not in checkpoint(p).checkpoint_payload.get("projection_receipts", {})
    assert any(record.message == "framework_event_batch_projection_unsettled"
        and record.automatic_replay is False for record in caplog.records)
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["rollback", "ack", "cancel_waiter"])
async def test_batch_rows_and_receipts_keep_one_real_commit(projected_case, monkeypatch, failure):
    import src.runtime.framework_application_projection as commits

    p = projected_case
    events = list(p.result.result_asset.runtime_result.events)
    record, save = commits.save_event_projection_commits, p.s.h.store._append_projected_events_sync
    entered, release, finished = Event(), Event(), Event()
    def record_part(*args, **kwargs):
        result = record(*args, **kwargs)
        if failure == "rollback":
            raise ConnectionError("injected event collection rollback")
        if failure == "cancel_waiter":
            entered.set()
            assert release.wait(30), "event collection not released"
        return result
    def save_part(*args, **kwargs):
        try:
            result = save(*args, **kwargs)
            if failure == "ack":
                raise ConnectionError("injected committed event collection ACK loss")
            return result
        finally:
            finished.set()
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(commits, "save_event_projection_commits", record_part)
        patch.setattr(p.s.h.store, "_append_projected_events_sync", save_part)
        operation = asyncio.create_task(p.s.h.store.append_projected_events(
            p.s.session.id, events, framework_projection=write(p)))
        if failure == "cancel_waiter":
            try:
                assert await asyncio.to_thread(entered.wait, 30)
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 30)
        else:
            with pytest.raises(ConnectionError, match="injected"):
                await operation
    committed = failure != "rollback"
    parts = checkpoint(p).checkpoint_payload.get("projection_receipts", {})
    assert ("event_projection_commits" in parts) is committed
    if not committed:
        assert database_digest(p.s) == before
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    saved = database_digest(p.s)
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert database_digest(p.s) == saved and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["session", "owner", "formal"])
async def test_last_receipt_cannot_cross_any_original_lease(projected_case, monkeypatch, lease):
    import src.runtime.framework_application_projection as commits

    p = projected_case
    events = list(p.result.result_asset.runtime_result.events)
    record = commits.build_event_projection_commits
    def cross_deadline(cur, settings, projection, event, *args, **kwargs):
        value = record(cur, settings, projection, event, *args, **kwargs)
        if event.id == events[-1].id:
            expire_lease(p, cur, lease, delay="-1 second")
        return value
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(commits, "build_event_projection_commits", cross_deadline)
        with pytest.raises(ContinuationLeaseLostError):
            await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert database_digest(p.s) == before
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))


@pytest.mark.asyncio
async def test_new_rows_publish_only_after_the_complete_batch_commits(projected_case):
    p = projected_case
    snapshot = await save_snapshot(p)
    asset = p.result.result_asset
    event = ExecutionEvent(id=asset.event_id("snapshot.saved"), session_id=p.s.session.id,
        timestamp=asset.projection_at, type="snapshot.saved", payload={"turn_id": p.s.binding.turn_id,
            "snapshot_id": snapshot.id, "snapshot_version": snapshot.version, "snapshot_stage": snapshot.stage})
    events = [*asset.runtime_result.events, event]
    published = []
    class HotMemory:
        async def append_event(self, session_id, value):
            receipts = checkpoint(p).checkpoint_payload["projection_receipts"]["event_projection_commits"]
            published.append((session_id, value, set(receipts["event_hashes"])))
    p.s.h.store.set_hot_memory_store(HotMemory())
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert published == [(p.s.session.id, event.model_dump(mode="json"), {item.id for item in events})]
    await p.s.h.store.append_projected_events(p.s.session.id, events, framework_projection=write(p))
    assert len(published) == 1


@pytest.mark.asyncio
async def test_concurrent_batches_preserve_one_set_of_original_receipts(projected_case):
    p = projected_case
    events = list(p.result.result_asset.runtime_result.events)
    original = await p.s.h.store.list_events(p.s.session.id)
    await asyncio.gather(*(p.s.h.store.append_projected_events(p.s.session.id, events,
        framework_projection=write(p)) for _ in range(3)))
    assert await p.s.h.store.list_events(p.s.session.id) == original
    receipt = checkpoint(p).checkpoint_payload["projection_receipts"]["event_projection_commits"]
    assert set(receipt["event_hashes"]) == {event.id for event in events}
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_empty_batch_does_not_read_or_change_any_original(projected_case, monkeypatch):
    p = projected_case
    before = database_digest(p.s)
    def forbidden(*args, **kwargs):
        raise AssertionError("An empty collection must not resolve a projection source")
    monkeypatch.setattr(ControlledCaseResultReader, "original_input_in_transaction", forbidden)
    await p.s.h.store.append_projected_events(p.s.session.id, [], framework_projection=write(p))
    assert database_digest(p.s) == before


@pytest.mark.asyncio
async def test_memory_store_cannot_grant_a_projection_transaction():
    with pytest.raises(ValueError, match="PostgreSQL owner transaction"):
        await InMemorySessionStore().append_projected_events("memory", [], framework_projection=SimpleNamespace())


@pytest.mark.asyncio
async def test_sole_finalizer_flushes_the_original_event_collection_once(projected_case, monkeypatch):
    p = projected_case
    append, collections = p.s.h.store.append_projected_events, []

    async def observed(session_id, events, **kwargs):
        collections.append([event.id for event in events])
        return await append(session_id, events, **kwargs)

    monkeypatch.setattr(p.s.h.store, "append_projected_events", observed)
    response = await finalize(p)
    assert collections == [[event.id for event in p.result.result_asset.runtime_result.events]]
    assert response.output.id == p.result.result_asset.assistant_message_id
    assert len(p.requests) == 2 and len(p.effects) == 1
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id is None
