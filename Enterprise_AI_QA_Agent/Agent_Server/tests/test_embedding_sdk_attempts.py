"""Count physical requests through the installed SDKs, using only loopback HTTP."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import socket
from threading import Thread
from types import SimpleNamespace

import pytest

from src.application.context.embedding_runtime_service import EmbeddingRuntimeService
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.application.model_clients.base import PROVIDER_NETWORK_ERRORS, ProviderClientError
from src.application.model_clients.embeddings import resolve_embedding_client
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.schemas.memory import MemoryWriteRequest
from src.schemas.memory_embedding_backfill import backfill_operation_id
from tests.test_embedding_runtime_cache import _FakeRedis
from tests.test_embedding_model_routing import _config
from tests.test_memory_embedding_backfill_receipts import memory_backfill, physical_backfill_rows
from tests.test_page_memory_projection import page_memory, page_arguments
from tests.test_page_memory_reconciliation import original_rows


def fresh_memory_runtime(h, config, *, store=None):
    embedding = EmbeddingRuntimeService(model_config_store=SimpleNamespace(
        get_for_application=lambda _application: config), settings=h.settings,
        redis_client=_FakeRedis(), cache_size=0)
    return MemoryRuntimeService(store if store is not None else h.store,
        embedding_runtime_service=embedding)


@contextmanager
def embedding_endpoint(transport, *, outcome=500, recover_after_first=False):
    requests = []
    state = SimpleNamespace(outcome=outcome)

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append({"path": self.path, "body": body})
            status = state.outcome if not recover_after_first or len(requests) == 1 else 200
            if status == "disconnect":
                self.connection.shutdown(socket.SHUT_RDWR)
                self.connection.close()
                return
            if status == 200:
                payload = ({"data": [{"index": 0, "embedding": [1.0, 0.0]}],
                    "model": "fixture-embedding", "usage": {"prompt_tokens": 1, "total_tokens": 1}}
                    if transport == "openai" else {"embeddings": [{"values": [1.0, 0.0]}]})
            else:
                payload = {"error": {"code": status, "status": "INTERNAL",
                    "message": "local embedding outcome unobserved"}}
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Retry-After", "0.001")
            self.end_headers()
            self.wfile.write(raw)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    config = _config(api_base_url=base + ("/v1" if transport == "openai" else "/v1beta"),
        provider=transport, api_key="fixture-local-http-only",
        model_id="fixture-embedding", transport=("openai_chat_completions"
            if transport == "openai" else "google_gemini_generate_content"))
    try:
        yield SimpleNamespace(config=config, requests=requests, state=state)
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()
        assert not thread.is_alive()


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_sdk_server_error_is_one_physical_request(transport):
    with embedding_endpoint(transport) as endpoint:
        client = resolve_embedding_client(endpoint.config, timeout_seconds=5)
        with pytest.raises(ProviderClientError) as failure:
            await client.embed(endpoint.config, "fixture-local-http-only", ["source text"])
        assert failure.value.status_code == 500
        assert len(endpoint.requests) == 1, endpoint.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
@pytest.mark.parametrize("outcome", [408, 409, 429, 503, "disconnect"])
async def test_sdk_does_not_hide_first_failure_with_a_later_success(transport, outcome):
    with embedding_endpoint(transport, outcome=outcome, recover_after_first=True) as endpoint:
        client = resolve_embedding_client(endpoint.config, timeout_seconds=5)
        with pytest.raises((ProviderClientError, *PROVIDER_NETWORK_ERRORS)):
            await client.embed(endpoint.config, "fixture-local-http-only", ["source text"])
        assert len(endpoint.requests) == 1, endpoint.requests


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_sdk_success_preserves_wire_input_and_vector(transport):
    with embedding_endpoint(transport, outcome=200) as endpoint:
        client = resolve_embedding_client(endpoint.config, timeout_seconds=5)
        vectors = await client.embed(endpoint.config, "fixture-local-http-only", ["source text"])
        assert vectors == [[1.0, 0.0]] and len(endpoint.requests) == 1
        request = endpoint.requests[0]
        if transport == "openai":
            assert request == {"path": "/v1/embeddings", "body": {
                "model": "fixture-embedding", "input": ["source text"], "encoding_format": "float"}}
        else:
            assert request == {"path": "/v1beta/models/fixture-embedding:batchEmbedContents",
                "body": {"requests": [{"model": "models/fixture-embedding",
                    "content": {"parts": [{"text": "source text"}], "role": "user"}}]}}


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_memory_unknown_survives_fresh_runtime_without_physical_resend(memory_backfill, transport):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="local HTTP source"))
    with embedding_endpoint(transport) as endpoint:
        with pytest.raises(ProviderClientError):
            await fresh_memory_runtime(h, endpoint.config).backfill_missing_embeddings(execute=True)
        receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
        assert receipt.status == "unknown" and receipt.response is None and receipt.applied_at is None
        assert len(endpoint.requests) == 1, endpoint.requests
        before = physical_backfill_rows(h)
        endpoint.state.outcome = 200
        restarted = PostgresVectorMemoryStore(h.settings)
        result = await fresh_memory_runtime(h, endpoint.config, store=restarted).backfill_missing_embeddings(execute=True)
        assert result["updated"] == 0 and result["withheld_operation_total"] == 1
        assert len(endpoint.requests) == 1 and await restarted.get_vector_record(point.id) is None
        assert physical_backfill_rows(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
async def test_saved_sdk_response_is_applied_without_another_http_request(memory_backfill, transport, monkeypatch):
    h = memory_backfill
    point = await h.store.write(MemoryWriteRequest(content="saved HTTP response"))
    with embedding_endpoint(transport, outcome=200) as endpoint:
        def fail_update(*_args, **_kwargs):
            raise ConnectionError("injected failure after SDK response persisted")

        with monkeypatch.context() as fault:
            fault.setattr(h.store, "_update_embeddings_sync", fail_update)
            with pytest.raises(ConnectionError):
                await fresh_memory_runtime(h, endpoint.config).backfill_missing_embeddings(execute=True)
        receipt = await h.store.get_embedding_backfill_operation(backfill_operation_id(point.id, point.updated_at))
        assert receipt.status == "completed" and receipt.applied_at is None
        assert receipt.response.vector == [1.0, 0.0] and len(endpoint.requests) == 1
        endpoint.state.outcome = 500
        restarted = PostgresVectorMemoryStore(h.settings)
        service = fresh_memory_runtime(h, endpoint.config, store=restarted)
        assert (await service.backfill_missing_embeddings(execute=True))["updated"] == 1
        after_apply = physical_backfill_rows(h)
        assert (await service.backfill_missing_embeddings(execute=True))["updated"] == 0
        assert len(endpoint.requests) == 1 and physical_backfill_rows(h) == after_apply
        assert (await restarted.get_vector_record(point.id)).embedding == [1.0, 0.0]
        applied = await restarted.get_embedding_backfill_operation(receipt.operation_id)
        assert applied.response == receipt.response and applied.applied_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai", "google"])
@pytest.mark.parametrize("outcome", [200, 500, "disconnect"])
async def test_page_frozen_source_and_sdk_result_survive_runtime_reconstruction(page_memory, transport, outcome):
    h = page_memory
    with embedding_endpoint(transport, outcome=outcome) as endpoint:
        first = await fresh_memory_runtime(h, endpoint.config).write_page_memory(**page_arguments())
        assert first.status == ("completed" if outcome == 200 else "unknown")
        assert len(endpoint.requests) == 1
        before = original_rows(h)
        endpoint.state.outcome = 500 if outcome == 200 else 200
        restarted = PostgresVectorMemoryStore(h.settings)
        repeated = await fresh_memory_runtime(h, endpoint.config, store=restarted).write_page_memory(**page_arguments())
        assert first == repeated and len(endpoint.requests) == 1
        assert original_rows(h) == before
