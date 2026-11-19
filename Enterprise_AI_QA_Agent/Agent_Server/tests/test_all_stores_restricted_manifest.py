"""Resume the original retained approval with restricted restored-store clients."""
from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os

import pytest
from redis.exceptions import NoPermissionError

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from tests.redis_runtime_acl import METRICS_COMMANDS, scoped_redis_runtime
from tests.test_execution_worker_cli import child_environment
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import postgres_commands
from tests.test_preinitialized_full_runtime import COMPONENTS, preinitialized_runtime_identity
from tests.test_rustfs_installed_manifest import (
    test_independent_retained_manifest_restores_pending_approval_with_scoped_objects as run_scoped_manifest,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases


pytestmark = pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL", "RUN_LIVE_EXECUTION_CLI_TESTS",
    "RUN_LIVE_RUSTFS_TESTS", "RUN_LIVE_MYSQL_BACKUP_TESTS")),
    reason="requires original fixed installs and authorized existing four-store backup services")


def read_database_identities(runtime):
    with postgres_connect(runtime) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT current_user AS name,current_database() AS database")
        pg = dict(cursor.fetchone())
    with mysql_raw_connection(runtime) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT CURRENT_USER() AS name,DATABASE() AS db")
        row = cursor.fetchone()
        mysql = {"name": row["name"], "database": row["db"]}
    return pg, mysql


@pytest.mark.asyncio
async def test_retained_original_approval_resumes_under_all_four_restricted_store_identities(
        tmp_path, scoped_installed_releases, postgres_commands, mysql_tools, decision="approved"):
    observed = {}
    passwords = []

    @asynccontextmanager
    async def restored_runtime(maintenance, processes):
        # The retained snapshot precedes the first Runner. Prepare its original
        # lazy component with maintenance rights before creating the runtime login.
        assert await PerfMetricsStore(maintenance).initialize()
        prefix = maintenance.orchestration.redis_task_stream.rsplit(":", 1)[0]
        patterns = (prefix + ":*", "qa:lease:*", "qa:fencing:*", "qa:quota:limits", "qa:quota:usage",
            "qa:cleanup:inventory_deliveries", maintenance.orchestration.cleanup_task_stream,
            "qa:session:*", "qa:turn:*")
        runtime_dir, observer_dir = tmp_path / "restored-redis-runtime", tmp_path / "restored-redis-observer"
        runtime_dir.mkdir()
        observer_dir.mkdir()
        async with preinitialized_runtime_identity(maintenance, processes) as runtime:
            async with scoped_redis_runtime(runtime_dir, key_patterns=patterns) as identity, scoped_redis_runtime(
                    observer_dir, key_patterns=(prefix + ":*",), application_commands=METRICS_COMMANDS) as observer:
                runtime.database.redis_url = identity.url
                runtime.database.redis_metrics_url = observer.url
                passwords.extend((runtime.database.postgres_password, runtime.database.mysql_password,
                    identity.password, observer.password))
                pg, mysql = read_database_identities(runtime)
                assert pg == {"name": runtime.database.postgres_user,
                    "database": maintenance.database.postgres_database}
                assert mysql == {"name": runtime.database.mysql_user + "@%",
                    "database": maintenance.database.mysql_database}
                assert await identity.client.acl_whoami() == identity.username
                assert await observer.client.acl_whoami() == observer.username
                with pytest.raises(NoPermissionError):
                    await identity.client.scan()
                with pytest.raises(NoPermissionError):
                    await observer.client.set(prefix + ":observer-write-denied", "denied")
                observed.update(postgres=pg, mysql=mysql, redis_user=identity.username,
                    redis_observer_user=observer.username,
                    maintenance_postgres_user=maintenance.database.postgres_user,
                    maintenance_mysql_user=maintenance.database.mysql_user)
                processes.env = child_environment(runtime)
                try:
                    yield runtime
                finally:
                    # Stop actual consumers before revoking Redis and database
                    # identities; outer manifest cleanup still has maintenance rights.
                    await processes.close()

    await run_scoped_manifest(tmp_path, scoped_installed_releases, postgres_commands, mysql_tools,
        decision, restored_runtime_factory=restored_runtime)
    installed = json.loads((tmp_path / "installed-manifest-result.json").read_bytes())
    restored = json.loads((tmp_path / "manifest-restore-evidence.json").read_bytes())
    outcome = json.loads((tmp_path / "sdk-main-result.json").read_bytes())
    runtime_names = {"sdk-main-api-restored", "sdk-v2-1", "sdk-run-terminal-ack", "sdk-v2-terminal-duplicate"}
    identities = {}
    for name, proof in installed["processes"].items():
        identity = proof["runtime_identity"]
        if name.removesuffix(".release.json") in runtime_names:
            assert identity == {"postgres_user": observed["postgres"]["name"],
                "mysql_user": observed["mysql"]["name"].removesuffix("@%"),
                "redis_user": observed["redis_user"], "redis_observer_user": observed["redis_observer_user"],
                "postgres_preinitialized_components": COMPONENTS,
                "mysql_preinitialized_components": ["model_configs", "application_configs", "channel_configs",
                    "sponsor_configs", "email_configs"], "checkpoint_auto_setup": False}
            identities[name] = identity
        else:
            assert identity["postgres_user"] == observed["maintenance_postgres_user"]
            assert identity["mysql_user"] == observed["maintenance_mysql_user"]
    assert set(identities) == {name + ".release.json" for name in runtime_names}
    assert outcome["provider_requests"] == (6 if decision == "approved" else 3)
    assert outcome["run"]["items"][0]["status"] == ("passed" if decision == "approved" else "blocked")
    if decision == "denied":
        assert outcome["phases"] == ["planning", "graph_tool", "graph_receipt"]
        assert outcome["job"]["status"] == "denied"
        assert outcome["report_entry"]["ai_stream_history_action"] is None
    assert restored["owned_target_removed_after_no_connections"]
    assert restored["mysql_restore_target_removed_after_no_connections"]
    for directory in ("restored-redis-runtime", "restored-redis-observer"):
        cleanup = json.loads((tmp_path / directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
        assert cleanup["original_admin_acl_unchanged"]
    assert not [line for line in (tmp_path / "sdk-main-api-restored.stderr").read_text(encoding="utf-8").splitlines()
        if "metrics_collect_failed" in line]
    (tmp_path / "all-stores-restricted-manifest-result.json").write_text(json.dumps({
        "decision": decision, "reference": installed["reference"], "manifest_id": installed["manifest_id"],
        "restored_runtime_processes": identities, "restored_database_identities": observed,
        "original_strict_retention_and_four_store_restore_preserved": True,
        "original_native_messages_and_sdk_runner_verified": True,
        "sdk_load_executed": decision == "approved",
        "denied_sdk_load_not_executed": decision == "denied",
        "runtime_scan_and_observer_write_denied": True,
        "owned_identities_revoked_before_target_cleanup": True,
        "maintenance_and_runtime_permissions_separated": True,
        "scope": "one retained approval; restored consumers restricted; source producers use maintenance fixture",
        "cross_host_real_supplier_or_all_modes_proven": False, "credentials_persisted": False}, indent=2),
        encoding="utf-8")
    for path in tmp_path.rglob("*"):
        if path.is_file():
            raw = path.read_bytes()
            assert not any(password.encode() in raw for password in passwords), path.name


@pytest.mark.asyncio
async def test_retained_original_denial_resumes_under_all_four_restricted_store_identities(
        tmp_path, scoped_installed_releases, postgres_commands, mysql_tools):
    await test_retained_original_approval_resumes_under_all_four_restricted_store_identities(
        tmp_path, scoped_installed_releases, postgres_commands, mysql_tools, decision="denied")
