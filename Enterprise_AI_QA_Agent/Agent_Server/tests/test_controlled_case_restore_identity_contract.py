"""Restore uses explicit maintenance credentials without rebinding source inputs."""
import hashlib

import pytest

from src.core.config import get_settings
from tests import framework_backup_trial as backup
from tests import test_restricted_controlled_case_restore_cli as restored


IDENTITY_FIELDS = ("postgres_user", "postgres_password", "mysql_user", "mysql_password",
    "redis_url", "redis_metrics_url")


def digest(settings, *, exclude=None):
    return hashlib.sha256(settings.model_dump_json(exclude=exclude).encode()).hexdigest()


def test_restore_maintenance_identity_preserves_all_selected_runtime_material_and_both_inputs():
    runtime = get_settings().model_copy(deep=True)
    maintenance = runtime.model_copy(deep=True)
    runtime.database.postgres_database = "owned_selected_source"
    runtime.database.mysql_database = "owned_selected_mysql"
    maintenance.database.postgres_database = "unrelated_default_database"
    maintenance.database.mysql_database = "unrelated_default_mysql"
    runtime.deep_agents.checkpoint_auto_setup = False
    for name in IDENTITY_FIELDS:
        setattr(runtime.database, name, "runtime-" + name)
        setattr(maintenance.database, name, "maintenance-" + name)
    runtime_before, maintenance_before = digest(runtime), digest(maintenance)
    selected = getattr(backup, "restore_maintenance_settings")(runtime, maintenance)
    assert selected is not runtime and selected is not maintenance
    assert all(getattr(selected.database, name) == getattr(maintenance.database, name) for name in IDENTITY_FIELDS)
    excluded = {"database": set(IDENTITY_FIELDS)}
    assert digest(selected, exclude=excluded) == digest(runtime, exclude=excluded)
    assert digest(runtime) == runtime_before and digest(maintenance) == maintenance_before
    same = backup.restore_maintenance_settings(runtime, runtime)
    assert same is not runtime and digest(same) == runtime_before


@pytest.mark.asyncio
async def test_restricted_source_selection_reuses_original_restore_release_and_oracle(tmp_path, monkeypatch):
    installed = (tmp_path, {}, [], [])

    class OriginalReached(Exception):
        pass

    async def original(directory, releases):
        assert directory == tmp_path and releases is installed
        raise OriginalReached

    monkeypatch.setattr(restored, "build_installed_release_pair", original)
    with pytest.raises(OriginalReached):
        await restored.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers(
            tmp_path, installed, (), None, "database_restore", source_identity="restricted")


def test_restricted_source_restore_covers_every_original_restore_boundary():
    from tests import test_source_and_target_restricted_formal_restore_cli as both

    def boundaries(function):
        marks = [mark for mark in function.pytestmark if mark.name == "parametrize" and mark.args[0] == "boundary"]
        return {value for mark in marks for value in mark.args[1]}

    expected = boundaries(
        restored.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers)
    actual = boundaries(both.test_original_pending_pg_restore_runs_source_and_target_with_restricted_store_identities)
    assert expected == actual
