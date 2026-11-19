"""Keep MySQL maintenance in stores and verify prepared runtime schemas read-only."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from src.core.config import Settings
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MySQLSchemaRelation:
    table: str
    columns: tuple[str, ...]
    unique_keys: tuple[tuple[str, ...], ...] = ()
    auto_increment_columns: tuple[str, ...] = ()


def mysql_identifier(name: str) -> str:
    return "`" + name.replace("`", "``") + "`"


def mysql_schema_unavailable(table: str, reason: str) -> None:
    logger.warning("mysql_preinitialized_relation_unavailable",
        extra={"schema_relation": table, "schema_reason": reason})
    raise ValueError(f"MySQL relation {table} must be preinitialized by maintenance ({reason})")


def initialize_mysql_component(settings: Settings, component: str,
    relations: tuple[MySQLSchemaRelation, ...], initialize: Callable[[], None], *,
    verify: Callable[[Any], None] | None = None) -> None:
    # No upstream counterpart (checked: postgres_schema_lifecycle,
    # MySQLModelConfigStore.initialize, channel_config_store._ensure_unique_index):
    # use the existing store-owned maintenance/readiness boundary for MySQL.
    prepared = component in settings.database.mysql_preinitialized_components
    context = {"schema_component": component, "schema_mode": "preinitialized" if prepared else "automatic"}
    logger.info("mysql_component_initialization_started", extra=context)
    try:
        if prepared:
            _verify_relations(settings, relations, verify)
        else:
            initialize()
    except Exception as exc:
        logger.error("mysql_component_initialization_failed", extra={**context, "error_type": type(exc).__name__})
        raise
    logger.info("mysql_component_initialized", extra=context)


def _verify_relations(settings: Settings, relations: tuple[MySQLSchemaRelation, ...],
    verify: Callable[[Any], None] | None) -> None:
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT @@session.lock_wait_timeout AS timeout")
        original_timeout = cur.fetchone()["timeout"]
        try:
            cur.execute("SET SESSION lock_wait_timeout=%s", (settings.database.mysql_schema_check_timeout_seconds,))
            cur.execute("START TRANSACTION READ ONLY")
            for relation in relations:
                cur.execute("SELECT COLUMN_NAME,EXTRA FROM information_schema.columns "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (relation.table,))
                columns = {row["COLUMN_NAME"]: row["EXTRA"] for row in cur.fetchall()}
                if not columns:
                    mysql_schema_unavailable(relation.table, "relation_missing")
                if not set(relation.columns) <= columns.keys():
                    mysql_schema_unavailable(relation.table, "columns_missing")
                # Acquire the real metadata/read lock and prove column access.
                table = mysql_identifier(relation.table)
                cur.execute(f"SELECT {','.join(mysql_identifier(name) for name in relation.columns)} FROM {table} LIMIT 0")
                for name in relation.auto_increment_columns:
                    if "auto_increment" not in columns[name].split():
                        mysql_schema_unavailable(relation.table, "auto_increment_missing")
                cur.execute("SELECT INDEX_NAME,COLUMN_NAME,SUB_PART FROM information_schema.statistics "
                    "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s AND NON_UNIQUE=0 ORDER BY INDEX_NAME,SEQ_IN_INDEX",
                    (relation.table,))
                indexes = {}
                for row in cur.fetchall():
                    indexes.setdefault(row["INDEX_NAME"], []).append(row)
                keys = {frozenset(row["COLUMN_NAME"] for row in rows) for rows in indexes.values()
                    if all(row["COLUMN_NAME"] is not None and row["SUB_PART"] is None for row in rows)}
                if any(frozenset(key) not in keys for key in relation.unique_keys):
                    mysql_schema_unavailable(relation.table, "unique_key_missing")
            if verify is not None:
                verify(cur)
        finally:
            # Session settings survive pool return. Restore even after a failed
            # readiness query, and never commit store-owned verification work.
            conn.rollback()
            cur.execute("SET SESSION lock_wait_timeout=%s", (original_timeout,))
