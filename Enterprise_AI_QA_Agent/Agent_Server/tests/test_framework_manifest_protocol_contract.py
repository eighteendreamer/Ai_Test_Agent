"""The manifest trial forwards the selected protocol to the original main."""
from __future__ import annotations

import pytest

from tests import test_framework_installed_manifest as trial
from tests.test_framework_chat_models import TRANSPORTS


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_scope", [False, True], ids=["maintenance-default", "restored-runtime"])
@pytest.mark.parametrize("transport", [None, *TRANSPORTS], ids=["default", *TRANSPORTS])
async def test_manifest_trial_forwards_protocol_without_replacing_original_main(tmp_path, monkeypatch, transport, runtime_scope):
    reference = {"archive_sha256": "a" * 64, "size_bytes": 1, "source_revision": "b" * 40}
    installed = (tmp_path, {}, [], [])

    async def releases(directory, evidence):
        assert directory == tmp_path and evidence is installed
        return tmp_path / "store", [reference, reference], [tmp_path / "old", tmp_path / "new"]

    class MainReached(Exception):
        pass

    async def main(directory, release, decision, selected, *, runtime_factory, approval_wait_probe,
        submission_deadline_seconds):
        assert directory == tmp_path and decision == "approved"
        assert release[1] == tmp_path / "new"
        assert selected == (transport or "openai_chat_completions")
        assert submission_deadline_seconds==300
        assert callable(runtime_factory) and callable(approval_wait_probe)
        raise MainReached

    monkeypatch.setattr(trial, "build_installed_release_pair", releases)
    monkeypatch.setattr(trial, "run_main", main)
    kwargs = {} if transport is None else {"transport": transport}
    if runtime_scope:
        kwargs["restored_runtime_factory"] = object()
    with pytest.raises(MainReached):
        await trial.test_independent_manifest_restore_continues_original_pending_approval(
            tmp_path, installed, (), (), "approved", "retention", **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", [None, "approved", "denied"], ids=["default", "approved", "denied"])
async def test_all_stores_restore_forwards_decision_to_original_scoped_manifest(tmp_path, monkeypatch, decision):
    from tests import test_all_stores_restricted_manifest as restricted

    class OriginalReached(Exception):
        pass

    async def original(directory, installed, postgres, mysql, selected, *, restored_runtime_factory):
        assert directory == tmp_path and installed == "installed"
        assert postgres == "postgres" and mysql == "mysql"
        assert selected == (decision or "approved")
        assert callable(restored_runtime_factory)
        raise OriginalReached

    monkeypatch.setattr(restricted, "run_scoped_manifest", original)
    kwargs = {} if decision is None else {"decision": decision}
    with pytest.raises(OriginalReached):
        await restricted.test_retained_original_approval_resumes_under_all_four_restricted_store_identities(
            tmp_path, "installed", "postgres", "mysql", **kwargs)
