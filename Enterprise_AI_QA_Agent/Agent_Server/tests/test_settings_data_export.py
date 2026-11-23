from __future__ import annotations

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes import settings as settings_routes
from src.infrastructure.redis_export_task_store import RedisExportTaskStore


class FakeRedis:
    def __init__(self) -> None:
        self.hashes: dict[str, dict[bytes, bytes]] = {}
        self.lists: dict[str, list[bytes]] = {}
        self.expirations: dict[str, int] = {}

    async def ping(self) -> bool:
        return True

    async def aclose(self) -> None:
        return None

    async def hsetnx(self, name: str, key: str, value: str) -> bool:
        row = self.hashes.setdefault(name, {})
        encoded_key = key.encode("utf-8")
        if encoded_key in row:
            return False
        row[encoded_key] = value.encode("utf-8")
        return True

    async def hset(self, name: str, *, mapping: dict[str, Any]) -> int:
        row = self.hashes.setdefault(name, {})
        added = 0
        for key, value in mapping.items():
            encoded_key = key.encode("utf-8")
            added += encoded_key not in row
            row[encoded_key] = str(value).encode("utf-8")
        return added

    async def hgetall(self, name: str) -> dict[bytes, bytes]:
        return dict(self.hashes.get(name, {}))

    async def expire(self, name: str, ttl: int) -> bool:
        if name not in self.hashes and name not in self.lists:
            return False
        self.expirations[name] = int(ttl)
        return True

    async def delete(self, *names: str) -> int:
        deleted = 0
        for name in names:
            deleted += int(name in self.hashes or name in self.lists)
            self.hashes.pop(name, None)
            self.lists.pop(name, None)
            self.expirations.pop(name, None)
        return deleted

    async def rpush(self, name: str, *values: bytes) -> int:
        rows = self.lists.setdefault(name, [])
        rows.extend(value if isinstance(value, bytes) else str(value).encode("utf-8") for value in values)
        return len(rows)

    async def llen(self, name: str) -> int:
        return len(self.lists.get(name, []))

    async def lrange(self, name: str, start: int, stop: int) -> list[bytes]:
        rows = self.lists.get(name, [])
        return list(rows[start : stop + 1])


class ExportStore:
    def __init__(self, count: int = 1) -> None:
        self.count = count

    async def count_sessions(self) -> int:
        return self.count

    async def bulk_export(self, progress_fn=None) -> list[dict]:
        if progress_fn is not None:
            await asyncio.to_thread(progress_fn, self.count)
        return [
            {"id": f"session-{index}", "title": "导出的会话"}
            for index in range(self.count)
        ]


class FailedExportStore:
    async def count_sessions(self) -> int:
        return 1

    async def bulk_export(self, progress_fn=None) -> list[dict]:
        raise RuntimeError("database connection details must not reach the client")


class PrivatePayloadFailureExportStore:
    def __init__(self, marker: str = "PRIVATE_EXPORT_BODY_MARKER") -> None:
        self.marker = marker

    async def count_sessions(self) -> int:
        return 1

    async def bulk_export(self, progress_fn=None) -> list[dict]:
        raise RuntimeError(self.marker)


def _client(
    task_store: RedisExportTaskStore,
    *,
    session_count: int = 1,
    store: Any | None = None,
) -> TestClient:
    app = FastAPI()
    app.include_router(settings_routes.router, prefix="/api/v1")
    app.state.store = store or ExportStore(session_count)
    app.state.export_task_store = task_store
    return TestClient(app)


def _wait_until_done(client: TestClient, task_id: str) -> dict:
    deadline = time.monotonic() + 2
    while time.monotonic() < deadline:
        response = client.get(f"/api/v1/settings/data/export/progress/{task_id}")
        if response.status_code == 200 and response.json()["status"] != "running":
            return response.json()
        time.sleep(0.01)
    raise AssertionError(f"export task {task_id} did not finish")


def _assert_safe_export_error_log(caplog, event: str, task_id: str | None) -> None:
    records = [record for record in caplog.records
        if record.name == settings_routes.__name__ and record.getMessage() == event]
    record, = records
    assert record.task_id
    if task_id is not None:
        assert record.task_id == task_id
    assert record.error_type == "RuntimeError"


def test_export_task_ids_do_not_collide_within_one_second(monkeypatch) -> None:
    class FrozenDateTime:
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 10, 1, 12, 0, 0, tzinfo=tz or UTC)

    monkeypatch.setattr(settings_routes, "datetime", FrozenDateTime)
    redis = FakeRedis()
    task_store = RedisExportTaskStore("redis://unused", client=redis)

    with _client(task_store) as client:
        first = client.post("/api/v1/settings/data/export/start").json()["task_id"]
        second = client.post("/api/v1/settings/data/export/start").json()["task_id"]

    assert first != second


def test_export_is_pollable_and_downloadable_across_workers_and_retries() -> None:
    shared_redis = FakeRedis()
    worker_a_store = RedisExportTaskStore("redis://unused", client=shared_redis)
    worker_b_store = RedisExportTaskStore("redis://unused", client=shared_redis)

    with (
        _client(worker_a_store, session_count=70) as worker_a,
        _client(worker_b_store, session_count=70) as worker_b,
    ):
        started = worker_a.post("/api/v1/settings/data/export/start").json()
        task_id = started["task_id"]
        state = _wait_until_done(worker_b, task_id)

        first = worker_b.get(f"/api/v1/settings/data/export/download/{task_id}")
        second = worker_b.get(f"/api/v1/settings/data/export/download/{task_id}")

    assert state == {"progress": 70, "total": 70, "status": "done", "error": None}
    assert first.status_code == 200
    assert second.status_code == 200
    assert second.content == first.content
    assert first.json()["sessions"] == [
        {"id": f"session-{index}", "title": "导出的会话"}
        for index in range(70)
    ]


def test_backup_download_keeps_native_transcript_out_of_logs(caplog) -> None:
    marker = "PRIVATE_NATIVE_TRANSCRIPT_MARKER"
    transcript = [{"type": "ai", "data": {"content": marker,
        "additional_kwargs": {"provider_signature": "FIXTURE_SIGNATURE"}}}]
    payload = {"id": "session-framework", "metadata": {"framework_transcript_asset": {
        "framework_messages": transcript}}, "snapshots": [{"graph_state": {
            "messages": transcript, "system_prompt": "PRIVATE_FROZEN_PROMPT"}}]}

    class TranscriptExportStore:
        async def count_sessions(self) -> int:
            return 1

        async def bulk_export(self, progress_fn=None) -> list[dict]:
            if progress_fn is not None:
                await asyncio.to_thread(progress_fn, 1)
            return [payload]

    task_store = RedisExportTaskStore("redis://unused", client=FakeRedis())
    with caplog.at_level(logging.INFO, logger=settings_routes.__name__):
        with _client(task_store, store=TranscriptExportStore()) as client:
            task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
            _wait_until_done(client, task_id)
            response = client.get(f"/api/v1/settings/data/export/download/{task_id}")

    assert response.status_code == 200
    assert response.json()["sessions"] == [payload]
    assert marker in response.text and "PRIVATE_FROZEN_PROMPT" in response.text
    assert marker not in caplog.text and "PRIVATE_FROZEN_PROMPT" not in caplog.text
    completed, = [record for record in caplog.records
        if record.name == settings_routes.__name__ and record.getMessage() == "settings_export_completed"]
    assert completed.session_count == 1


def test_empty_export_downloads_as_an_empty_session_array() -> None:
    redis = FakeRedis()
    task_store = RedisExportTaskStore("redis://unused", client=redis)

    with _client(task_store, session_count=0) as client:
        task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
        state = _wait_until_done(client, task_id)
        response = client.get(f"/api/v1/settings/data/export/download/{task_id}")

    assert state["status"] == "done"
    assert response.status_code == 200
    assert response.json()["session_count"] == 0
    assert response.json()["sessions"] == []


def test_export_task_state_and_result_share_their_retention_ttl() -> None:
    async def run() -> None:
        redis = FakeRedis()
        store = RedisExportTaskStore("redis://unused", client=redis, ttl_seconds=10)
        task_id = "a" * 32
        await store.create_task(task_id, total=1)
        await store.complete_task(task_id, [{"id": "session-1"}])

        meta_key = f"qa-agent:settings-export:{task_id}:meta"
        result_key = f"qa-agent:settings-export:{task_id}:sessions"
        assert redis.expirations[meta_key] == 10
        assert redis.expirations[result_key] == 10
        assert await store.result_count(task_id) == 1

    asyncio.run(run())


def test_export_failure_is_reported_without_exposing_internal_exception() -> None:
    redis = FakeRedis()
    task_store = RedisExportTaskStore("redis://unused", client=redis)

    with _client(task_store, store=FailedExportStore()) as client:
        task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
        state = _wait_until_done(client, task_id)

    assert state["status"] == "error"
    assert state["error"] == "Export failed. Check server logs."
    assert "database connection details" not in state["error"]


def test_export_failure_log_keeps_diagnostic_context_without_exception_body(caplog) -> None:
    redis = FakeRedis()
    task_store = RedisExportTaskStore("redis://unused", client=redis)

    with caplog.at_level(logging.ERROR, logger=settings_routes.__name__):
        with _client(task_store, store=PrivatePayloadFailureExportStore()) as client:
            task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
            state = _wait_until_done(client, task_id)

    assert state["status"] == "error"
    failure_log, = [record for record in caplog.records
        if record.name == settings_routes.__name__ and record.getMessage() == "settings_export_failed"]
    assert failure_log.task_id == task_id
    assert failure_log.error_type == "RuntimeError"
    assert "PRIVATE_EXPORT_BODY_MARKER" not in caplog.text


def test_export_start_failure_log_omits_exception_body(caplog, monkeypatch) -> None:
    marker = "PRIVATE_EXPORT_CREATE_MARKER"
    task_store = RedisExportTaskStore("redis://unused", client=FakeRedis())

    async def fail_create(task_id: str, *, total: int) -> None:
        raise RuntimeError(marker)

    monkeypatch.setattr(task_store, "create_task", fail_create)
    with caplog.at_level(logging.ERROR, logger=settings_routes.__name__):
        with _client(task_store) as client:
            response = client.post("/api/v1/settings/data/export/start")

    assert response.status_code == 503
    _assert_safe_export_error_log(caplog, "settings_export_task_create_failed", None)
    assert marker not in caplog.text


def test_export_status_write_failure_log_omits_exception_bodies(caplog, monkeypatch) -> None:
    task_store = RedisExportTaskStore("redis://unused", client=FakeRedis())
    bundle_marker = "PRIVATE_EXPORT_BUNDLE_MARKER"
    status_marker = "PRIVATE_EXPORT_STATUS_MARKER"

    async def fail_status(task_id: str, *, message: str) -> None:
        raise RuntimeError(status_marker)

    monkeypatch.setattr(task_store, "fail_task", fail_status)
    with caplog.at_level(logging.ERROR, logger=settings_routes.__name__):
        with _client(task_store, store=PrivatePayloadFailureExportStore(bundle_marker)) as client:
            task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
            deadline = time.monotonic() + 2
            while client.app.state.export_background_tasks and time.monotonic() < deadline:
                time.sleep(0.01)

    _assert_safe_export_error_log(caplog, "settings_export_failed", task_id)
    _assert_safe_export_error_log(caplog, "settings_export_failure_status_write_failed", task_id)
    assert bundle_marker not in caplog.text
    assert status_marker not in caplog.text


def test_export_stream_failure_log_omits_exception_body(caplog, monkeypatch) -> None:
    marker = "PRIVATE_EXPORT_STREAM_MARKER"
    task_store = RedisExportTaskStore("redis://unused", client=FakeRedis())

    async def fail_read(task_id: str, *, start: int, count: int) -> list[bytes]:
        raise RuntimeError(marker)

    with caplog.at_level(logging.ERROR, logger=settings_routes.__name__):
        with _client(task_store) as client:
            task_id = client.post("/api/v1/settings/data/export/start").json()["task_id"]
            _wait_until_done(client, task_id)
            monkeypatch.setattr(task_store, "read_result_batch", fail_read)
            with pytest.raises(RuntimeError, match="Export stream failed.") as stream_error:
                client.get(f"/api/v1/settings/data/export/download/{task_id}")

    _assert_safe_export_error_log(caplog, "settings_export_stream_failed", task_id)
    assert marker not in caplog.text
    assert marker not in str(stream_error.value)
    assert stream_error.value.__suppress_context__ is True
