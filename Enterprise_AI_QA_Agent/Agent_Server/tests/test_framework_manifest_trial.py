"""The formal restore trial must reject unsafe fixture state before I/O."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [None, "consumer", "queue_close"])
async def test_formal_case_reports_failure_to_restore_before_releasing_evidence(monkeypatch, failure):
    from tests import test_controlled_case_execution_cli as formal

    events = []

    @asynccontextmanager
    async def restore():
        try:
            yield
            events.append("consumed")
        finally:
            events.append("restore_exit")

    async def close():
        events.append("queue_close")
        if failure == "queue_close":
            raise RuntimeError(failure)

    class Cleanup:
        async def delete(self, *keys):
            assert keys == ("qa:test:v2", "qa:test:v2:dead_letter")
            events.append("streams")

        async def exists(self, *keys):
            return 0

        async def aclose(self):
            events.append("closed")

    monkeypatch.setattr(formal, "Redis", SimpleNamespace(from_url=lambda url: Cleanup()))
    queue = SimpleNamespace(stream="qa:test:v2", close=close)

    async def execute():
        async with formal.formal_execution_scope(queue, "unused") as (stack, session_events):
            assert not session_events
            await stack.enter_async_context(restore())
            if failure == "consumer":
                raise RuntimeError(failure)

    if failure:
        with pytest.raises(RuntimeError, match=failure):
            await execute()
        assert "consumed" not in events
    else:
        await execute()
        assert events == ["queue_close", "streams", "closed", "consumed", "restore_exit"]
    assert events[-1] == "restore_exit"


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["settled", "lease:metadata", "lease:registry", "quota:usage",
    "cleanup:inventory_deliveries", "foreign"])
async def test_manifest_trial_includes_parent_and_restored_sessions_only_after_settlement(state):
    from tests import framework_manifest_trial as trial

    suffix = "a" * 16
    namespace = f"qa:test:lease:{suffix}"
    settings = SimpleNamespace(database=SimpleNamespace(postgres_database="up_execution_cli_" + suffix),
        orchestration=SimpleNamespace(resource_lease_namespace=namespace if state != "foreign" else "qa"))
    sessions = ["a" * 32, "b" * 32, "c" * 32]
    events = [f"qa:session:{session}:events" for session in sessions]
    counters = [namespace + ":quota:limits", namespace + ":fencing:agent"]
    foreign = {"qa:tasks:cleanup", "qa:test:lease:foreign:quota:limits", "qa:session:foreign:events"}
    keys = {*events, *counters, *foreign}
    if state not in {"settled", "foreign"}:
        keys.add(namespace + ":" + state)
    original = keys.copy()

    class Client:
        async def exists(self, *names):
            return len(keys.intersection(names))

        async def hgetall(self, key):
            assert key == namespace + ":quota:usage"
            return {b"agent": b"1"} if state == "quota:usage" else {}

        async def delete(self, *names):
            assert set(names) == {*events, *counters}
            keys.difference_update(names)
            return len(names)

    if state != "settled":
        with pytest.raises(AssertionError, match="unsettled|namespace"):
            await trial.remove_trial_redis_state(Client(), settings, sessions)
        assert keys == original
        return
    assert set(trial.trial_redis_state(settings, sessions[:2])) == {*events[:2], *counters}
    assert await trial.remove_trial_redis_state(Client(), settings, sessions) == 5
    assert keys == foreign


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["live_process", "foreign_key"])
async def test_manifest_trial_rejects_nonquiesced_or_foreign_state_before_io(tmp_path, invalid):
    from tests.framework_manifest_trial import restored_formal_manifest

    processes = SimpleNamespace(children=[(SimpleNamespace(poll=lambda: None), None, None)]
        if invalid == "live_process" else [])
    keys = ["qa:quota:usage"] if invalid == "foreign_key" else ["qa:test:owned:stream"]
    # Settings/objects deliberately have no I/O interface. Rejection must
    # happen before settings copy, database reads, archive writes or deletion.
    with pytest.raises(AssertionError, match="Stop owned producers|owned Redis"):
        async with restored_formal_manifest(object(), processes, tmp_path, producer_task_id="original",
            session_id="owned-session", commands=(), mysql_tools=(), tables=[], redis_keys=keys,
            objects=object(), object_references={}):
            pytest.fail("Invalid restore trial was admitted")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_strict_manifest_trial_rejects_live_producer_before_observing_or_writing(tmp_path):
    from tests.framework_manifest_trial import restored_formal_manifest

    processes = SimpleNamespace(children=[(SimpleNamespace(poll=lambda: None), None, None)])
    with pytest.raises(AssertionError, match="Stop owned producers"):
        async with restored_formal_manifest(object(), processes, tmp_path, producer_task_id="original",
            session_id="owned-session", commands=(), mysql_tools=(), tables=[],
            redis_keys=["qa:test:owned:stream"], objects=object(), object_references={},
            require_quiescence=True, before_restore=lambda *_: pytest.fail("Live source reached backup gate")):
            pytest.fail("Live source was admitted into a schema3 backup")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
async def test_retention_manifest_trial_rejects_live_producer_before_observing_or_writing(tmp_path):
    from tests.framework_manifest_trial import restored_formal_manifest

    processes = SimpleNamespace(children=[(SimpleNamespace(poll=lambda: None), None, None)])
    with pytest.raises(AssertionError, match="Stop owned producers"):
        async with restored_formal_manifest(object(), processes, tmp_path, producer_task_id="original",
            session_id="owned-session", commands=(), mysql_tools=(), tables=[],
            redis_keys=["qa:test:owned:stream"], objects=object(), object_references={},
            require_quiescence=True, require_retention_complete=True,
            before_restore=lambda *_: pytest.fail("Live source reached retention gate")):
            pytest.fail("Live source was admitted into a strict retention backup")
    assert list(tmp_path.iterdir()) == []
