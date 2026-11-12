from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone

import pytest

from src.application.context.embedding_runtime_service import (
    EmbeddingBatchResult,
    EmbeddingConfigurationUnavailable,
    EmbeddingRuntimeService,
)
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.infrastructure.model_config_store import (
    ModelApplicationConfigMissing,
    MySQLModelConfigStore,
)
from src.application.runtime.tool_runtime_service import (
    ToolExecutionContext,
    ToolRuntimeService,
)
from src.schemas.memory import MemoryPoint
from src.schemas.memory import (
    MEMORY_EMBEDDING_OPERATION_ID_KEY,
    MEMORY_EMBEDDING_OPERATION_STATUS_KEY,
    MemoryWriteRequest,
)


class _EmbeddingService:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed_texts(self, texts, **_kwargs):
        self.calls.append(list(texts))
        return EmbeddingBatchResult(
            vectors=[[1.0, 0.0, 0.0] for _ in texts],
            model_name="embedding-test",
            provider="openai",
            adapter="openai_compatible_embeddings",
            original_dimension=3,
            stored_dimension=3,
            latency_ms=1,
        )


class _BrokenEmbeddingService:
    async def embed_texts(self, _texts, **_kwargs):
        raise ConnectionError("embedding-provider-private-failure")


class _MissingConfigurationEmbeddingService:
    async def embed_texts(self, _texts, **_kwargs):
        raise EmbeddingConfigurationUnavailable("embedding_retrieval")


class _ShortEmbeddingService:
    async def embed_texts(self, _texts, **_kwargs):
        return EmbeddingBatchResult(
            vectors=[],
            model_name="embedding-test",
            provider="openai",
            adapter="openai_compatible_embeddings",
            original_dimension=3,
            stored_dimension=3,
            latency_ms=1,
        )


class _MemoryStore:
    backend = "test"

    def __init__(self) -> None:
        self.search_requests = []
        self.write_requests = []

    async def initialize(self):
        return None

    async def refresh_connection_status(self):
        return self.backend

    async def search(self, request):
        self.search_requests.append(request)
        return []

    async def count_documents(self, _request):
        return 0

    async def write(self, request):
        self.write_requests.append(request)
        return MemoryPoint(
            id="memory-1",
            scope=request.scope,
            kind=request.kind,
            content=request.content,
            summary=request.summary,
            tags=request.tags,
            session_id=request.session_id,
            turn_id=request.turn_id,
            trace_id=request.trace_id,
            source=request.source,
            stale=request.stale,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            metadata=request.metadata,
        )

    async def list_points(self, _request):
        return []

    async def count_missing_embeddings(self):
        return 12

    async def count_memory_embedding_operation_receipts(self):
        return 0


class _BackfillStore(_MemoryStore):
    def __init__(self) -> None:
        super().__init__()
        now = datetime.now(timezone.utc)
        self.points = [
            MemoryPoint(
                id=f"missing-{index}",
                content=f"content-{index}",
                summary=f"summary-{index}",
                created_at=now,
                updated_at=now,
            )
            for index in range(2)
        ]
        self.updated_items = []
        self.backfill_operations = {}

    async def count_missing_embeddings(self):
        return len(self.points)

    async def list_missing_embeddings(self, limit):
        return self.points[:limit]

    async def update_embeddings(self, items):
        self.updated_items.extend(items)
        return len(items)

    async def prepare_embedding_backfill(self, points):
        from src.schemas.memory_embedding_backfill import (
            MemoryEmbeddingBackfillOperation, MemoryEmbeddingBackfillWork,
            backfill_input_sha256, backfill_operation_id,
        )

        return [MemoryEmbeddingBackfillWork(MemoryEmbeddingBackfillOperation(
            operation_id=backfill_operation_id(point.id, point.updated_at), memory_id=point.id,
            source_updated_at=point.updated_at, request_sha256=backfill_input_sha256(point),
            invocation_id="unit-invocation", status="invoking", started_at=datetime.now(timezone.utc),
        ), True) for point in points]

    async def record_embedding_backfill_outcomes(self, operations):
        self.backfill_operations.update({operation.operation_id: operation for operation in operations})

    async def apply_embedding_backfill(self, operations):
        return await self.update_embeddings([
            (operation.memory_id, operation.response.vector, operation.response.metadata()) for operation in operations
        ])


class _PageMemoryStore(_BackfillStore):
    async def prepare_page_memory(self, intent):
        from src.schemas.page_memory_projection import PageMemoryReceipt, PreparedPageMemory
        from src.schemas.memory_embedding_backfill import backfill_operation_id

        point = (await self.write(intent.request)).model_copy(update={"id": intent.memory_id})
        return PreparedPageMemory(point, PageMemoryReceipt(intent=intent, source_updated_at=point.updated_at,
            source_row_sha256="a" * 64, embedding_operation_id=backfill_operation_id(point.id, point.updated_at)))

    async def get_embedding_backfill_operation(self, operation_id):
        return self.backfill_operations.get(operation_id)

    async def apply_embedding_backfill(self, operations):
        updated = await super().apply_embedding_backfill(operations)
        for operation in operations:
            self.backfill_operations[operation.operation_id] = operation.model_copy(update={
                "applied_at": datetime.now(timezone.utc), "applied_row_sha256": "b" * 64})
        return updated


def test_memory_runtime_attaches_query_and_write_embeddings() -> None:
    async def run() -> None:
        store = _PageMemoryStore()
        embedding = _EmbeddingService()
        service = MemoryRuntimeService(
            store,
            embedding_runtime_service=embedding,
        )

        await service.retrieve_for_turn(
            "session-1",
            "trace-1",
            "find my previous login test",
            {"mode_key": "security_testing"},
        )
        assert store.search_requests[0].metadata_filters["__query_embedding"] == [
            1.0,
            0.0,
            0.0,
        ]

        await service.write_page_memory(
            "session-1",
            "turn-1",
            "trace-1",
            "Login",
            "https://example.test/login",
            "Login form discovered",
            source_call_id="page-call",
        )
        _, vector, metadata = store.updated_items[0]
        assert vector == [1.0, 0.0, 0.0]
        assert "embedding" not in store.write_requests[0].metadata
        assert metadata["embedding_model"] == "embedding-test"

    asyncio.run(run())


def test_embedding_backfill_is_preview_only_by_default() -> None:
    async def run() -> None:
        embedding = _EmbeddingService()
        service = MemoryRuntimeService(
            _MemoryStore(),
            embedding_runtime_service=embedding,
        )
        result = await service.backfill_missing_embeddings(limit=5)
        assert result == {
            "execute": False,
            "missing_total": 12,
            "backfillable_total": 12,
            "withheld_operation_total": 0,
            "requested": 5,
            "updated": 0,
        }
        assert embedding.calls == []

    asyncio.run(run())


def test_memory_point_does_not_expose_internal_embedding_operation_metadata():
    from datetime import datetime, timezone

    point = MemoryPoint(
        id="memory-with-operation",
        content="public memory text",
        created_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        metadata={
            MEMORY_EMBEDDING_OPERATION_ID_KEY: "stable-operation-id",
            MEMORY_EMBEDDING_OPERATION_STATUS_KEY: "unknown",
            "project_id": "project-public",
        },
    )

    assert point.metadata == {"project_id": "project-public"}


def test_embedding_backfill_rejects_short_provider_response_without_partial_update(caplog) -> None:
    async def run() -> None:
        store = _BackfillStore()
        service = MemoryRuntimeService(
            store,
            embedding_runtime_service=_ShortEmbeddingService(),
        )
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        with pytest.raises(ValueError, match="different number of vectors"):
            await service.backfill_missing_embeddings(
                limit=2,
                batch_size=2,
                execute=True,
            )
        assert store.updated_items == []

    asyncio.run(run())
    records = [
        record for record in caplog.records
        if record.getMessage() == "memory_embedding_backfill_invalid_response"
    ]
    assert len(records) == 1
    assert records[0].request_count == 2
    assert records[0].vector_count == 0
    assert records[0].status == "unknown"


def test_turn_memory_embedding_failure_is_visible_without_exposing_content(caplog) -> None:
    async def run() -> None:
        service = MemoryRuntimeService(
            _MemoryStore(),
            embedding_runtime_service=_BrokenEmbeddingService(),
        )
        request = MemoryWriteRequest(
            content="private user content that must not enter diagnostics",
            summary="private summary",
            session_id="session-embedding-failure",
            turn_id="turn-embedding-failure",
            trace_id="trace-embedding-failure",
        )
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        result = await service._attach_embeddings([request])
        assert result == [request]

    asyncio.run(run())
    records = [record for record in caplog.records if record.getMessage() == "memory_embedding_attach_failed"]
    assert len(records) == 1
    record = records[0]
    assert record.session_id == "session-embedding-failure"
    assert record.turn_id == "turn-embedding-failure"
    assert record.request_count == 1
    assert record.status == "unknown"
    assert record.fallback == "unembedded_requests"
    assert "embedding-provider-private-failure" not in caplog.text
    assert "private user content" not in caplog.text
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    ContextFilter().filter(records[0])
    rendered = ContextFormatter(LOG_FORMAT).format(records[0])
    assert rendered.split("] ", 1)[0].endswith(" unknown")
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
        "error_type": "ConnectionError",
        "fallback": "unembedded_requests",
        "request_count": 1,
    }
    assert "embedding-provider-private-failure" not in rendered


def test_turn_memory_missing_embedding_configuration_is_distinct_from_unknown(caplog) -> None:
    async def run() -> None:
        service = MemoryRuntimeService(
            _MemoryStore(),
            embedding_runtime_service=_MissingConfigurationEmbeddingService(),
        )
        request = MemoryWriteRequest(
            content="private content",
            session_id="session-embedding-config",
            turn_id="turn-embedding-config",
            trace_id="trace-embedding-config",
        )
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        assert await service._attach_embeddings([request]) == [request]

    asyncio.run(run())
    records = [record for record in caplog.records
        if record.getMessage() == "memory_embedding_configuration_unavailable"]
    assert len(records) == 1
    assert records[0].application == "embedding_retrieval"
    assert records[0].status == "unavailable"
    assert records[0].fallback == "unembedded_requests"
    assert "private content" not in caplog.text
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    ContextFilter().filter(records[0])
    rendered = ContextFormatter(LOG_FORMAT).format(records[0])
    diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
    assert diagnostics == {
        "application": "embedding_retrieval",
        "fallback": "unembedded_requests",
        "request_count": 1,
    }
    assert rendered.split("] ", 1)[0].endswith(" unavailable")
    assert "private content" not in rendered


def test_embedding_missing_application_configuration_is_rejected_before_client_creation(monkeypatch) -> None:
    settings = type("Settings", (), {
        "model": type("Model", (), {"llm_request_timeout_seconds": 1})(),
    })()
    model_store = object.__new__(MySQLModelConfigStore)
    monkeypatch.setattr(model_store, "list_all", lambda: [])
    with pytest.raises(ModelApplicationConfigMissing) as missing:
        model_store.get_for_application("embedding_retrieval")
    assert missing.value.args == ("embedding_retrieval",)
    service = EmbeddingRuntimeService(
        model_config_store=model_store,
        settings=settings,
    )
    monkeypatch.setattr(
        "src.application.context.embedding_runtime_service.resolve_embedding_client",
        lambda *_args, **_kwargs: pytest.fail("provider client must not be created"),
    )

    async def run() -> None:
        with pytest.raises(EmbeddingConfigurationUnavailable) as error:
            await service.embed_texts(["query"])
        assert error.value.application == "embedding_retrieval"

    asyncio.run(run())


def test_embedding_model_store_key_error_is_not_misclassified_as_missing_application(monkeypatch) -> None:
    settings = type("Settings", (), {
        "model": type("Model", (), {"llm_request_timeout_seconds": 1})(),
    })()
    model_store = object.__new__(MySQLModelConfigStore)
    def broken_list_all():
        raise KeyError("malformed_model_row")
    monkeypatch.setattr(model_store, "list_all", broken_list_all)
    service = EmbeddingRuntimeService(model_config_store=model_store, settings=settings)

    async def run() -> None:
        with pytest.raises(KeyError, match="malformed_model_row") as error:
            await service.embed_texts(["query"])
        assert not isinstance(error.value, EmbeddingConfigurationUnavailable)

    asyncio.run(run())


def test_embedding_backfill_missing_configuration_is_visible_without_provider_retry(caplog) -> None:
    async def run() -> None:
        service = MemoryRuntimeService(
            _BackfillStore(),
            embedding_runtime_service=_MissingConfigurationEmbeddingService(),
        )
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        with pytest.raises(EmbeddingConfigurationUnavailable):
            await service.backfill_missing_embeddings(limit=2, batch_size=2, execute=True)

    asyncio.run(run())
    records = [record for record in caplog.records
        if record.getMessage() == "memory_embedding_backfill_configuration_unavailable"]
    assert len(records) == 1
    assert records[0].application == "embedding_retrieval"
    assert records[0].request_count == 2
    assert records[0].status == "unavailable"


def test_memory_query_missing_configuration_falls_back_as_unavailable(caplog) -> None:
    async def run() -> None:
        service = MemoryRuntimeService(
            _MemoryStore(),
            embedding_runtime_service=_MissingConfigurationEmbeddingService(),
        )
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        assert await service._build_search_filters("query", {}) == {}

    asyncio.run(run())
    records = [record for record in caplog.records
        if record.getMessage() == "memory_query_embedding_unavailable"]
    assert len(records) == 1
    assert records[0].application == "embedding_retrieval"
    assert records[0].status == "unavailable"
    assert not [record for record in caplog.records
        if record.getMessage() == "memory_query_embedding_failed"]


def test_turn_memory_embedding_short_response_keeps_all_requests_and_is_visible(caplog) -> None:
    async def run() -> None:
        service = MemoryRuntimeService(
            _MemoryStore(),
            embedding_runtime_service=_ShortEmbeddingService(),
        )
        requests = [
            MemoryWriteRequest(content="first", session_id="session-short", turn_id="turn-short"),
            MemoryWriteRequest(content="second", session_id="session-short", turn_id="turn-short"),
        ]
        caplog.set_level("WARNING", logger="src.application.context.memory_runtime_service")
        result = await service._attach_embeddings(requests)
        assert result == requests

    asyncio.run(run())
    records = [record for record in caplog.records if record.getMessage() == "memory_embedding_attach_invalid_response"]
    assert len(records) == 1
    assert records[0].request_count == 2
    assert records[0].vector_count == 0
    assert records[0].status == "unknown"
    assert records[0].fallback == "unembedded_requests"


class _HistoryStore:
    def __init__(self) -> None:
        self.question_calls = 0

    async def get_session(self, _session_id):
        raise AssertionError("all_sessions must not load a full current session")

    async def list_recent_questions(self, **_kwargs):
        self.question_calls += 1
        return [
            {
                "session_id": "session-2",
                "role": "user",
                "content": "What failed last time?",
                "created_at": "2026-07-18T12:00:00+00:00",
            }
        ]


def test_all_session_questions_use_one_batch_query_path() -> None:
    async def run() -> None:
        store = _HistoryStore()
        service = ToolRuntimeService.__new__(ToolRuntimeService)
        service._session_store = store
        result = await service._run_session_history(
            {"action": "list_questions", "scope": "all_sessions", "limit": 10},
            ToolExecutionContext(
                session_id="current-session",
                turn_id="turn-1",
                trace_id="trace-1",
                user_message="history",
                normalized_input="history",
                context_bundle={},
            ),
        )

        assert store.question_calls == 1
        assert result["questions"][0]["content"] == "What failed last time?"

    asyncio.run(run())
