"""Create owned databases with the source catalog contract, never template defaults."""
import logging

from src.infrastructure.postgres_identifiers import postgres_relation_sql


logger = logging.getLogger(__name__)


def _postgres_sql_literal(value: str) -> str:
    if not isinstance(value, str) or "\x00" in value:
        raise ValueError("PostgreSQL catalog text must be a NUL-free string.")
    return "'" + value.replace("'", "''") + "'"


def create_postgres_test_database(connection, database: str) -> tuple[str, str, str]:
    """Reuse the CLI Harness contract; callers own UUID/lifecycle and autocommit.

    Read only the connected source's catalog. Do not alter template0, database
    defaults, client decoding, or any existing database to accommodate a test.
    """
    encoding, collation, character_type = connection.exec_driver_sql(
        "SELECT pg_encoding_to_char(encoding), datcollate, datctype "
        "FROM pg_database WHERE datname=current_database()"
    ).one()
    connection.exec_driver_sql(
        f"CREATE DATABASE {postgres_relation_sql((database,))} TEMPLATE template0 "
        f"ENCODING {_postgres_sql_literal(encoding)} "
        f"LC_COLLATE {_postgres_sql_literal(collation)} "
        f"LC_CTYPE {_postgres_sql_literal(character_type)}"
    )
    logger.info("postgres_test_database_created", extra={"test_database": database,
        "encoding": encoding, "collation": collation, "character_type": character_type})
    return encoding, collation, character_type
