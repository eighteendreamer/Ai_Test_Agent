"""Observe owned server backends after client pools/processes have closed."""
import logging
import time


logger = logging.getLogger(__name__)


def wait_for_owned_database_disconnect(connection, database: str) -> None:
    """Use the original H12 bound; callers prove ownership before any deletion."""
    deadline = time.monotonic() + 5
    observed_pending = False
    while True:
        active = connection.exec_driver_sql("SELECT pid FROM pg_stat_activity WHERE datname=%s", (database,)).all()
        if not active:
            if observed_pending:
                logger.info("postgres_test_database_disconnected", extra={"test_database": database})
            return
        if not observed_pending:
            logger.info("postgres_test_database_disconnect_waiting",
                extra={"test_database": database, "backend_count": len(active)})
            observed_pending = True
        if time.monotonic() >= deadline:
            logger.error("postgres_test_database_disconnect_unconfirmed",
                extra={"test_database": database, "backend_pids": [row[0] for row in active]})
            raise AssertionError(f"Owned test database still has live connections: {database}")
        # Pool disposal/process exit initiates disconnect. Wait for those same
        # owned backends to finish; never terminate a backend or reset data here.
        time.sleep(.05)
