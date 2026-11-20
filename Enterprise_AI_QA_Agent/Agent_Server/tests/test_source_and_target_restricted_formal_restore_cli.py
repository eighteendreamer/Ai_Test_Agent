"""The same original formal restore with both producer and consumer identities."""
import json

import pytest

from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from tests import test_restricted_controlled_case_restore_cli as original
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import postgres_commands
from tests.test_rustfs_installed_sdk import scoped_installed_releases


pytestmark = original.pytestmark


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [
    "database_restore", "completed_database_restore", "redis_database_restore", "mysql_redis_database_restore",
])
async def test_original_pending_pg_restore_runs_source_and_target_with_restricted_store_identities(
    tmp_path, scoped_installed_releases, postgres_commands, request, boundary,
):
    await original.test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers(
        tmp_path, scoped_installed_releases, postgres_commands, request, boundary,
        source_identity="restricted")
    result = json.loads((tmp_path / "restricted-restored-formal-result.json").read_bytes())
    prepared = json.loads((tmp_path / "preinitialized-full-runtime.json").read_bytes())
    assert result["source_identity"] == "restricted" and not result["source_uses_maintenance_fixture"]
    completed = boundary == "completed_database_restore"
    manifest = boundary == "mysql_redis_database_restore"
    restored_count = 4 if completed else 6
    assert result["boundary"] == boundary and result["restored_consumer_count"] == restored_count
    assert len(result["processes"]) == (12 if manifest else 11)
    assert len(prepared["outcomes"]) == 3 and all(item["returncode"] == 0 for item in prepared["outcomes"])
    identity = result["database_identities"]
    assert identity["source_postgres_user"] != identity["restored_postgres"]["name"]
    assert identity["source_mysql_user"] != identity["restored_mysql"]["name"].removesuffix("@%")
    assert identity["source_redis_user"] != identity["redis_user"]
    assert identity["source_redis_observer_user"] != identity["redis_observer_user"]
    settings = get_settings()
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        for name in (identity["source_postgres_user"], identity["restored_postgres"]["name"]):
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (name,))
            assert cur.fetchone() is None
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        for name in (identity["source_mysql_user"], identity["restored_mysql"]["name"].removesuffix("@%")):
            cur.execute("SELECT 1 FROM mysql.user WHERE User=%s", (name,))
            assert cur.fetchone() is None
    for directory in (tmp_path, tmp_path / "redis-observer",
        tmp_path / "restored-redis-runtime", tmp_path / "restored-redis-observer"):
        cleanup = json.loads((directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
        assert cleanup["original_admin_acl_unchanged"]
    (tmp_path / "source-and-target-restricted-formal-result.json").write_text(json.dumps({
        "boundary": result["boundary"], "reference": result["reference"],
        "prepared_source_outcomes": 3, "source_business_entries": 7 if completed else 5,
        "maintenance_restore_entries": 1 if manifest else 0, "restored_business_entries": restored_count,
        "distinct_source_and_target_runtime_identities": True, "owned_runtime_identities_removed": True,
        "original_formal_restore_and_oracle_preserved": True, "real_supplier_or_cross_host_proven": False},
        indent=2), encoding="utf-8")
