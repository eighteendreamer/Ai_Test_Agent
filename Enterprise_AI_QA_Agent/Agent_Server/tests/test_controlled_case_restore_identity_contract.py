"""Restore uses explicit maintenance credentials without rebinding source inputs."""
import hashlib

from src.core.config import get_settings
from tests import framework_backup_trial as backup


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
