"""The formal restore trial must reject unsafe fixture state before I/O."""
from types import SimpleNamespace

import pytest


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
