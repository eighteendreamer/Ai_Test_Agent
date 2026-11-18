from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
import asyncio
import threading
from time import monotonic

import pytest

from src.infrastructure import postgres_test_case_embedding_store as store_module
from src.infrastructure.postgres_test_case_embedding_store import (
    PostgresTestCaseEmbeddingStore,
)
from src.infrastructure.postgres_runtime import postgres_connect
from src.core.config import DatabaseConfig
from tests.test_case_embedding_application import case_vector_job
from tests.test_embedding_job_recovery import embedding_job


class _Cursor:
    def __init__(self, commands: list[str]) -> None:
        self._commands = commands

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def execute(self, statement, _parameters=None):
        self._commands.append(statement.lstrip().split(maxsplit=1)[0].upper())

    def fetchone(self):
        return {"table_oid": 1}


class _Connection:
    def __init__(self, transactions: list[list[str]]) -> None:
        self._transactions = transactions

    def __enter__(self):
        self.commands: list[str] = []
        self._transactions.append(self.commands)
        return self

    def __exit__(self, *_):
        return False

    def cursor(self):
        return _Cursor(self.commands)


def _store(monkeypatch) -> tuple[PostgresTestCaseEmbeddingStore, list[list[str]]]:
    settings = SimpleNamespace(
        database=DatabaseConfig(
            redis_url="redis://127.0.0.1:1/0",
            postgres_test_case_embedding_table="test_case_embeddings",
            postgres_test_case_table="test_cases",
            postgres_test_case_version_table="test_case_versions",
        )
    )
    transactions: list[list[str]] = []
    monkeypatch.setattr(
        store_module,
        "postgres_connect",
        lambda _settings: _Connection(transactions),
    )
    return PostgresTestCaseEmbeddingStore(settings), transactions


def _write(
    version_id: str, *, dimension: int = 2, embedding_version: str = "version-1"
) -> store_module.TestCaseEmbeddingWrite:
    return store_module.TestCaseEmbeddingWrite(
        case_id="case-1",
        case_version_id=version_id,
        project_id="project-1",
        content="sample",
        content_hash="hash",
        embedding=[1.0] + [0.0] * (dimension - 1),
        embedding_model_key="model-key",
        embedding_provider="local",
        embedding_model_id="model-id",
        embedding_version=embedding_version,
        embedding_dimension=dimension,
    )


def test_index_ddl_is_once_per_version_dimension_and_outside_write_transaction(monkeypatch) -> None:
    store, transactions = _store(monkeypatch)

    store._upsert_sync(_write("version-1"))
    store._upsert_sync(_write("version-2"))
    store._upsert_sync(_write("version-3", dimension=3))
    store._upsert_sync(_write("version-4", embedding_version="version-2"))

    assert transactions == [
        ["SELECT", "SELECT", "CREATE"],
        ["INSERT"],
        ["INSERT"],
        ["SELECT", "SELECT", "CREATE"],
        ["INSERT"],
        ["SELECT", "SELECT", "CREATE"],
        ["INSERT"],
    ]


def test_concurrent_writes_prepare_same_index_once(monkeypatch) -> None:
    store, transactions = _store(monkeypatch)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(store._upsert_sync, [_write("version-1"), _write("version-2")]))

    assert sum(command == "CREATE" for transaction in transactions for command in transaction) == 1
    assert sum(command == "INSERT" for transaction in transactions for command in transaction) == 2


def test_failed_index_prepare_does_not_start_row_write_or_poison_retry(monkeypatch) -> None:
    store, transactions = _store(monkeypatch)
    prepare = store._ensure_ann_index
    attempts = 0

    def fail_once(cursor, version: str, dimension: int) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError("simulated index preparation failure")
        prepare(cursor, version, dimension)

    monkeypatch.setattr(store, "_ensure_ann_index", fail_once)
    with pytest.raises(OSError, match="index preparation failure"):
        store._upsert_sync(_write("version-1"))
    store._upsert_sync(_write("version-1"))

    assert attempts == 2
    assert transactions == [[], ["SELECT", "SELECT", "CREATE"], ["INSERT"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("first_outcome", ["commit", "rollback"])
async def test_distinct_stores_serialize_captured_first_index_creation_in_postgres(case_vector_job, monkeypatch, first_outcome):
    """Captured pg_class_relname_nsp_index race: hold first DDL uncommitted."""
    h = case_vector_job
    first, second = (PostgresTestCaseEmbeddingStore(h.settings) for _ in range(2))
    created, release, entered = threading.Event(), threading.Event(), threading.Event()
    second_pid = []
    first_ensure, second_ensure = first._ensure_ann_index, second._ensure_ann_index
    def hold_first(cur, version, dimension):
        first_ensure(cur, version, dimension)
        created.set()
        if not release.wait(15):
            raise TimeoutError("controlled first ANN preparation was not released")
        if first_outcome == "rollback":
            raise ConnectionError("controlled first ANN DDL rollback")
    def observe_second(cur, version, dimension):
        cur.execute("SELECT pg_backend_pid() AS pid")
        second_pid.append(cur.fetchone()["pid"])
        entered.set()
        second_ensure(cur, version, dimension)
    monkeypatch.setattr(first, "_ensure_ann_index", hold_first)
    monkeypatch.setattr(second, "_ensure_ann_index", observe_second)
    one = asyncio.create_task(asyncio.to_thread(first._prepare_ann_index_sync, "emb_459428da01adfb71", 2))
    two = None
    try:
        assert await asyncio.to_thread(created.wait, 10)
        two = asyncio.create_task(asyncio.to_thread(second._prepare_ann_index_sync, "emb_459428da01adfb71", 2))
        assert await asyncio.to_thread(entered.wait, 10)
        deadline = monotonic() + 5
        observed = None
        while monotonic() < deadline:
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT wait_event_type,wait_event FROM pg_stat_activity WHERE pid=%s", (second_pid[0],))
                row = cur.fetchone()
            observed = row["wait_event"] if row else None
            if row and row["wait_event_type"] == "Lock":
                break
            await asyncio.sleep(.01)
        assert observed == "advisory", f"ANN first-use DDL did not coordinate in PostgreSQL: {observed}"
    finally:
        release.set()
        results = await asyncio.gather(one, *([two] if two is not None else []), return_exceptions=True)
    assert len(results) == 2 and results[1] is None
    assert results[0] is None if first_outcome == "commit" else isinstance(results[0], ConnectionError)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT count(*) AS total FROM pg_indexes WHERE tablename=%s AND indexdef LIKE %s",
            (h.settings.database.postgres_test_case_embedding_table, "%USING hnsw%"))
        assert cur.fetchone()["total"] == 1
        cur.execute(f"SELECT count(*) AS total FROM {h.vectors._table}")
        assert cur.fetchone()["total"] == 0
