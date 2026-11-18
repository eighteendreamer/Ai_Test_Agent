"""Separate existing store initialization from read-only runtime readiness."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import logging
from typing import Any

from psycopg import sql
from sqlalchemy.exc import ProgrammingError

from src.core.config import Settings
from src.infrastructure.postgres_identifiers import postgres_relation_parts, postgres_relation_sql
from src.infrastructure.postgres_runtime import postgres_connect

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PostgresConflictTarget:
    columns: tuple[str, ...]
    # Trusted store-owned SQL, never an environment value or API input.
    predicate: str


@dataclass(frozen=True)
class PostgresSchemaRelation:
    table: str
    columns: tuple[str, ...]
    unique_keys: tuple[tuple[str, ...], ...] = ()
    conflict_keys: tuple[tuple[str, ...], ...] = ()
    serial_columns: tuple[str, ...] = ()
    conflict_targets: tuple[PostgresConflictTarget, ...] = ()


def initialize_postgres_component(
    settings: Settings,
    component: str,
    relations: tuple[PostgresSchemaRelation, ...],
    initialize: Callable[[], None],
    *,
    verify: Callable[[Any], None] | None = None,
) -> None:
    # No upstream counterpart (checked: checkpoint_provider._verify_schema,
    # runtime schema inventory, ResourceQuotaStore.initialize): stores retain
    # their original DDL; explicitly preinitialized components verify instead.
    preinitialized = component in settings.database.postgres_preinitialized_components
    context = {"schema_component": component,
        "schema_mode": "preinitialized" if preinitialized else "automatic"}
    logger.info("postgres_component_initialization_started", extra=context)
    try:
        if preinitialized:
            _verify_relations(settings, relations, verify)
        else:
            initialize()
    except Exception as exc:
        logger.error("postgres_component_initialization_failed",
            extra={**context, "error_type": type(exc).__name__})
        raise
    logger.info("postgres_component_initialized", extra=context)


def _unavailable(table: str, reason: str) -> None:
    logger.warning("postgres_preinitialized_relation_unavailable",
        extra={"schema_relation": table, "schema_reason": reason})
    raise ValueError(f"PostgreSQL relation {table} must be preinitialized by maintenance ({reason})")


def _verify_relations(settings: Settings, relations: tuple[PostgresSchemaRelation, ...],
    verify: Callable[[Any], None] | None = None) -> None:
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION READ ONLY")
        timeout = str(settings.database.postgres_schema_check_timeout_ms)
        cur.execute("SELECT set_config('statement_timeout',%s,true),set_config('lock_timeout',%s,true)",
            (timeout, timeout))
        for relation in relations:
            table = postgres_relation_sql(postgres_relation_parts(relation.table))
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            if oid is None:
                _unavailable(table, "relation_missing")
            cur.execute("SELECT attname FROM pg_catalog.pg_attribute "
                "WHERE attrelid=%s AND attnum>0 AND NOT attisdropped", (oid,))
            columns = {row["attname"] for row in cur.fetchall()}
            if not set(relation.columns) <= columns:
                _unavailable(table, "columns_missing")
            # Acquire the normal read lock, retain it until the read-only
            # transaction ends, and check the login's actual column access.
            cur.execute(sql.SQL("SELECT {} FROM {} LIMIT 0").format(
                sql.SQL(",").join(sql.Identifier(name) for name in relation.columns),
                sql.SQL(table)))
            for column in relation.serial_columns:
                _verify_serial_column(cur, table, column)
            for target in relation.conflict_targets:
                _verify_conflict_target(cur, table, relation.columns, target)
            if not relation.unique_keys and not relation.conflict_keys:
                continue
            # pg_index distinguishes key attributes from INCLUDE attributes.
            # Business uniqueness can be deferred; INSERT ON CONFLICT requires
            # immediate indexes. Neither contract depends on name or key order.
            # PostgreSQL 18: catalog-pg-index and sql-insert.
            cur.execute("SELECT array_agg(a.attname ORDER BY k.position) AS columns,i.indimmediate "
                "FROM pg_catalog.pg_index i "
                "CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY k(attribute_number,position) "
                "JOIN pg_catalog.pg_attribute a "
                "ON a.attrelid=i.indrelid AND a.attnum=k.attribute_number "
                "WHERE i.indrelid=%s AND i.indisunique AND i.indisvalid AND i.indisready "
                "AND i.indpred IS NULL AND i.indexprs IS NULL "
                "AND k.position<=i.indnkeyatts GROUP BY i.indexrelid,i.indimmediate", (oid,))
            indexes = cur.fetchall()
            keys = {frozenset(row["columns"]) for row in indexes}
            if any(frozenset(key) not in keys for key in relation.unique_keys):
                _unavailable(table, "unique_key_missing")
            conflict_keys = {frozenset(row["columns"]) for row in indexes if row["indimmediate"]}
            if any(frozenset(key) not in conflict_keys for key in relation.conflict_keys):
                _unavailable(table, "conflict_key_missing")
        if verify is not None:
            verify(cur)


def _verify_conflict_target(cur, table: str, columns: tuple[str, ...], target: PostgresConflictTarget) -> None:
    # PostgreSQL EXPLAIN without ANALYZE plans but never executes the INSERT.
    # Ask its own partial-index inference instead of parsing catalog SQL or
    # comparing index names. Explicit NULL values avoid all declared defaults.
    statement = sql.SQL("EXPLAIN (ANALYZE FALSE, FORMAT JSON) INSERT INTO {} ({}) VALUES ({}) "
        "ON CONFLICT ({}) WHERE {} DO NOTHING").format(
            sql.SQL(table), sql.SQL(",").join(sql.Identifier(name) for name in columns),
            sql.SQL(",").join(sql.SQL("NULL") for _ in columns),
            sql.SQL(",").join(sql.Identifier(name) for name in target.columns), sql.SQL(target.predicate))
    try:
        cur.execute(statement)
    except ProgrammingError as exc:
        if getattr(exc.orig, "sqlstate", None) != "42P10":
            raise
        _unavailable(table, "conflict_predicate_unavailable")
    plan = cur.fetchone()["QUERY PLAN"][0]["Plan"]
    arbiters = plan.get("Conflict Arbiter Indexes")
    if not arbiters:
        _unavailable(table, "conflict_predicate_unavailable")
    # Planning alone may name a deferred constraint which execution cannot
    # use. Inspect the selected arbiters, with PostgreSQL's own name quoting.
    cur.execute("SELECT count(*) AS count,bool_and(i.indimmediate) AS immediate "
        "FROM pg_catalog.pg_index i JOIN pg_catalog.pg_class c ON c.oid=i.indexrelid "
        "WHERE i.indrelid=to_regclass(%s) AND "
        "(c.relname=ANY(%s) OR quote_ident(c.relname)=ANY(%s))", (table, arbiters, arbiters))
    inferred = cur.fetchone()
    if inferred["count"] != len(arbiters) or not inferred["immediate"]:
        _unavailable(table, "conflict_predicate_not_immediate")


def _verify_serial_column(cur, table: str, column: str) -> None:
    # session_message_order owns its sequence explicitly. Resolve the actual
    # dependency and canonical default using PostgreSQL's catalog; never call
    # nextval during readiness because sequence advances cannot be rolled back.
    cur.execute("SELECT pg_catalog.pg_get_serial_sequence(%s,%s) AS sequence", (table, column))
    sequence = cur.fetchone()["sequence"]
    if sequence is None:
        _unavailable(table, "serial_sequence_missing")
    cur.execute("SELECT pg_catalog.pg_get_expr(d.adbin,d.adrelid) AS expression,"
        "'nextval('||quote_literal(%s::regclass::text)||'::regclass)' AS expected "
        "FROM pg_catalog.pg_attrdef d JOIN pg_catalog.pg_attribute a "
        "ON a.attrelid=d.adrelid AND a.attnum=d.adnum "
        "WHERE d.adrelid=to_regclass(%s) AND a.attname=%s", (sequence, table, column))
    default = cur.fetchone()
    if default is None or default["expression"] != default["expected"]:
        _unavailable(table, "serial_default_unavailable")
    cur.execute("SELECT has_sequence_privilege(current_user,%s,'USAGE') "
        "OR has_sequence_privilege(current_user,%s,'UPDATE') AS usable", (sequence, sequence))
    if not cur.fetchone()["usable"]:
        _unavailable(table, "serial_privilege_unavailable")
