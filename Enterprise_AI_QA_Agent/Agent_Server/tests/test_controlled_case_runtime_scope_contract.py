"""Restricted formal-case acceptance must reuse the original complete chain."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest

from tests import test_controlled_case_execution_cli as formal
from tests import test_restricted_controlled_case_cli as restricted
from tests import test_restricted_controlled_case_restore_cli as restored


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["complete", "settlement_rollback", "stop_before_admission"])
async def test_formal_case_accepts_owned_runtime_without_replacing_api_or_workers(tmp_path, boundary, monkeypatch):
    monkeypatch.setenv("QA_ISOLATED_RUNTIME_REDIS_URL", "redis://127.0.0.1:1/4")

    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        assert directory == tmp_path and redis_url == "redis://127.0.0.1:1/4"
        raise RuntimeReached
        yield

    with pytest.raises(RuntimeReached):
        await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
            tmp_path, (), boundary, None, runtime_factory=runtime, maintenance_settings=object(),
            object_bucket="owned-formal-bucket", worker_stream="qa:test:owned:formal:v2",
            stream_observer_url="redis://127.0.0.1:1/0")


def test_restricted_formal_case_includes_original_atomic_settlement_loss():
    function = restricted.test_independent_formal_case_preserves_reviewed_versions_approvals_and_results_under_restricted_stores
    marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
    assert any("settlement_rollback" in mark.args[1] for mark in marks)


def test_restricted_formal_case_includes_stop_before_settlement_admission():
    function = restricted.test_independent_formal_case_preserves_reviewed_versions_approvals_and_results_under_restricted_stores
    marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
    assert any("stop_before_admission" in mark.args[1] for mark in marks)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [
    "database_restore", "completed_database_restore", "redis_database_restore", "mysql_redis_database_restore",
])
async def test_formal_restore_accepts_runtime_scope_after_original_backup(tmp_path, boundary, monkeypatch):
    monkeypatch.setenv("QA_ISOLATED_RUNTIME_REDIS_URL", "redis://127.0.0.1:1/4")

    class RuntimeReached(Exception):
        pass

    @asynccontextmanager
    async def runtime(directory, *, redis_url):
        assert directory == tmp_path and redis_url == "redis://127.0.0.1:1/4"
        raise RuntimeReached
        yield

    requested = []
    request = SimpleNamespace(getfixturevalue=lambda name: requested.append(name) or ("dump", "restore"))
    with pytest.raises(RuntimeReached):
        await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
            tmp_path, (), boundary, request, runtime_factory=runtime, restored_runtime_factory=object())
    assert requested == (["postgres_commands", "mysql_tools"] if boundary == "mysql_redis_database_restore"
        else ["postgres_commands"])


def test_restricted_formal_pg_restore_includes_original_completed_result_boundary():
    function = restored.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers
    marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
    assert any("completed_database_restore" in mark.args[1] for mark in marks)


def test_restricted_formal_restore_includes_original_redis_delivery_and_expiry_boundary():
    function = restored.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers
    marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
    assert any("redis_database_restore" in mark.args[1] for mark in marks)


def test_restricted_formal_restore_includes_original_mysql_manifest_and_local_artifact_boundary():
    function = restored.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers
    marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
    assert any("mysql_redis_database_restore" in mark.args[1] for mark in marks)
