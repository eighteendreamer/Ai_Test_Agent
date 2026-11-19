"""The CLI fixture must observe server disconnect after disposing its pool."""
import json
import os
from threading import Timer

import pytest

from src.core.config import get_settings
from src.infrastructure.sqlalchemy_runtime import postgres_engine
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_case_plan_run_creation import _wait_for_postgres_backend_exit


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires the original isolated PostgreSQL/MySQL/RustFS fixture and explicit Redis")


@pytest.mark.asyncio
async def test_cli_cleanup_waits_for_owned_server_disconnect_before_database_drop(tmp_path, monkeypatch):
    database = None
    held = None
    timer = None
    proof = {}
    try:
        async with isolated_runtime(tmp_path) as (settings, _, _, _, _):
            database = settings.database.postgres_database
            engine = postgres_engine(settings)
            held = engine.connect()
            backend_pid = held.exec_driver_sql("SELECT pg_backend_pid()").scalar()
            original_dispose = engine.dispose

            def dispose_with_delayed_server_disconnect(*args, **kwargs):
                nonlocal timer
                original_dispose(*args, **kwargs)
                # A real owned backend remains during the same boundary that
                # failed with count=1. No query/zero-connection assertion is mocked.
                timer = Timer(2, held.invalidate)
                timer.start()

            monkeypatch.setattr(engine, "dispose", dispose_with_delayed_server_disconnect)
            proof.update(database=database, backend_pid=backend_pid, disconnect_started_after_pool_dispose=True)
        proof["original_fixture_cleanup_completed"] = True
    finally:
        if timer is not None:
            timer.join(timeout=5)
            assert not timer.is_alive(), "The test-owned delayed disconnect did not finish"
        if held is not None:
            held.close()
        if "backend_pid" in proof:
            await _wait_for_postgres_backend_exit(get_settings(), proof["backend_pid"])
        # Preserve the original assertion failure, while removing only this
        # fixture's proven UUID database after its owned backend has closed.
        if database is not None:
            with postgres_engine(get_settings()).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                row = conn.exec_driver_sql("SELECT pg_get_userbyid(datdba)=current_user FROM pg_database WHERE datname=%s", (database,)).first()
                if row is not None:
                    assert row[0] is True and database.startswith("up_execution_cli_")
                    assert conn.exec_driver_sql("SELECT count(*) FROM pg_stat_activity WHERE datname=%s", (database,)).scalar() == 0
                    conn.exec_driver_sql(f'DROP DATABASE "{database}"')
                assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (database,)).first() is None
            proof["owned_database_absent_after_test"] = True
        (tmp_path / "cleanup-disconnect.json").write_text(json.dumps(proof, indent=2), encoding="utf-8")
