"""Select a native-state schema, never a runnable execution or recovery route."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import cache

from src.schemas.runtime_binding import RuntimeCheckpointSource


_schema_scope: ContextVar[tuple | None] = ContextVar("native_schema_scope", default=None)


@contextmanager
def native_schema_read_scope(cur):
    """Reuse compiled topology within one synchronous read, never checkpoint data.

    As with execution_context's event sink, nested readers inherit the scope
    only until the caller exits. Each SDK read still borrows the connection
    under its own savepoint and restores the caller's search path.
    """
    schemas = {}
    token = _schema_scope.set((cur, schemas))
    try:
        yield
    finally:
        schemas.clear()
        _schema_scope.reset(token)


def native_graph_schema(graph_input, *, source, saver):
    """Reuse each original builder inside the caller's source-only read scope.

    A kind is a schema selector, not version/artifact compatibility, RunItem
    ownership, result projection or admission authority. Existing Worker and
    Runtime capability checks remain closed for controlled execution.
    """
    source = RuntimeCheckpointSource.model_validate(source)
    if source.binding.runtime_kind == "deepagents":
        from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter

        return DeepAgentRuntimeAdapter(model_resolver=None).native_schema(graph_input, source=source, saver=saver)
    if source.binding.runtime_kind == "langgraph":
        from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter

        return ControlledCaseGraphAdapter(model_resolver=None, checkpointer_factory=None,
            model_call_policy=None).native_schema(graph_input, source=source, saver=saver)
    raise ValueError("Native schema reader does not support this runtime kind")


@contextmanager
def native_source_graph(cur, settings, source, preparation):
    """Lend the caller's connection to the original source-only SDK schema.

    Extracted from native_terminal's transaction recheck. The existing
    SQLAlchemy savepoint restores search_path on exceptions too; this port
    creates no pool/schema and never commits the caller's transaction.
    """
    from psycopg import sql
    from psycopg.rows import dict_row
    from src.application.deep_agents.fenced_postgres_saver import BoundPostgresReader
    from src.application.deep_agents.checkpoint_provider import checkpoint_serializer

    with cur.postgres_driver_connection() as connection, connection.cursor(row_factory=dict_row) as native_cur:
        native_cur.execute("SELECT current_setting('search_path') AS path")
        path = native_cur.fetchone()["path"]
        native_cur.execute("SELECT set_config('search_path', %s, true)",
            (sql.Identifier(settings.deep_agents.checkpoint_schema).as_string(connection),))
        scope = _schema_scope.get()
        schemas = scope[1] if scope is not None and scope[0] is cur else None
        key = (connection, settings.deep_agents.checkpoint_schema, source.model_dump_json(),
            preparation.model_dump_json()) if schemas is not None else None
        if schemas is not None and key in schemas:
            graph, reader = schemas[key]
        else:
            reader = BoundPostgresReader(connection, source=source, serde=checkpoint_serializer())
            graph = native_graph_schema(preparation, source=source, saver=reader)
            if schemas is not None:
                child_factory = getattr(graph, "native_subagent_schema", None)
                if child_factory is not None:
                    graph.native_subagent_schema = cache(child_factory)
                schemas[key] = graph, reader
        yield graph, reader
        native_cur.execute("SELECT set_config('search_path', %s, true)", (path,))
