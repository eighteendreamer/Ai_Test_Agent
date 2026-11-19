"""The original restricted identities can surround a restored-runtime lifetime."""
from __future__ import annotations

import pytest
from sqlalchemy.exc import ProgrammingError

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from tests import test_preinitialized_full_runtime as prepared
from tests.test_ai_stream_main_composition_live import committed_sdk_release

pytestmark = prepared.pytestmark


@pytest.mark.asyncio
async def test_reusable_runtime_scope_retains_original_grants_and_revokes_after_exception(
        tmp_path, committed_sdk_release):
    scope = getattr(prepared, "preinitialized_runtime_identity")
    observed = []

    class OwnedExit(Exception):
        pass

    async def exercise(maintenance, original_runtime, processes, queue, objects, owned):
        before = prepared.database_facts(maintenance, maintenance.deep_agents.checkpoint_schema)
        mysql_before = prepared.mysql_database_facts(maintenance)
        with pytest.raises(OwnedExit):
            async with scope(maintenance, processes) as runtime:
                assert runtime.database.postgres_user != original_runtime.database.postgres_user
                assert runtime.database.mysql_user != original_runtime.database.mysql_user
                assert runtime.database.postgres_database == maintenance.database.postgres_database
                assert runtime.database.mysql_database == maintenance.database.mysql_database
                assert runtime.database.postgres_preinitialized_components == prepared.COMPONENTS
                assert len(runtime.database.mysql_preinitialized_components) == len(prepared.MYSQL_FIELDS)
                assert runtime.deep_agents.checkpoint_auto_setup is False
                roles = runtime.database.postgres_user, runtime.database.mysql_user
                with postgres_connect(runtime) as connection, connection.cursor() as cursor:
                    cursor.execute("SELECT current_user AS name")
                    assert cursor.fetchone()["name"] == roles[0]
                with pytest.raises(ProgrammingError):
                    with postgres_connect(runtime) as connection, connection.cursor() as cursor:
                        cursor.execute('DELETE FROM "' + runtime.deep_agents.checkpoint_schema + '".checkpoints WHERE false')
                with mysql_raw_connection(runtime) as connection, connection.cursor() as cursor:
                    cursor.execute("SELECT CURRENT_USER() AS name")
                    assert cursor.fetchone()["name"] == roles[1] + "@%"
                observed.append(roles)
                raise OwnedExit
        assert all(child.poll() is not None for child, *_ in processes.children)
        with postgres_connect(maintenance) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (roles[0],))
            assert cursor.fetchone() is None
        with mysql_raw_connection(maintenance) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM mysql.user WHERE User=%s", (roles[1],))
            assert cursor.fetchone() is None
        assert prepared.database_facts(maintenance, maintenance.deep_agents.checkpoint_schema) == before
        assert prepared.mysql_database_facts(maintenance) == mysql_before

    await prepared.test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries(
        tmp_path, committed_sdk_release, runtime_exercise=exercise)
    assert len(observed) == 1
