"""An interrupted automatic summary cannot consume history or start the root model."""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
import os
import threading

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeError
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from tests.model_stream_metrics_assertions import ACTIVE, OBSERVATIONS, TOKENS, stream_metric
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import execute, force_summary, governed, history


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires actual RustFS with PG/Redis")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("interruption", ["cancel", "disconnect"])
async def test_summary_fault_keeps_unknown_reservation_without_main_request(
        harness, monkeypatch, tmp_path, transport, interruption):
    from src.application.deep_agents.native_terminal import collect_native_terminal
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from langchain_core.messages import AIMessage, HumanMessage, messages_to_dict

    force_summary(monkeypatch)
    loop = asyncio.get_running_loop()
    arrived, release, departed = asyncio.Event(), threading.Event(), threading.Event()
    server_failures, root_chunks = [], []
    labels = {"source": "native_graph", "transport": transport}
    before_tokens = stream_metric(TOKENS, **labels)
    before_count = stream_metric(OBSERVATIONS, **labels, outcome="measured")
    before_active = stream_metric(ACTIVE, transport=transport)

    def write_body(handler, raw):
        handler.wfile.flush()
        loop.call_soon_threadsafe(arrived.set)
        try:
            if not release.wait(15):
                server_failures.append("provider_release_timeout")
                return
            if interruption == "disconnect":
                handler.close_connection = True
                return
            try:
                handler.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                pass  # Owned client closed; no assertion about external effects.
        finally:
            departed.set()

    async def receive(text):
        root_chunks.append(text)

    with _provider(transport, write_body=write_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"):
                h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            factory, graphs = h.adapter._resolve_factory(), []

            def capture_graph(**kwargs):
                graph = factory(**kwargs)
                graphs.append((graph, kwargs["checkpointer"]))
                return graph

            # Observe the same built official graph, without replacing any
            # SDK/model, middleware, saver or invocation path.
            monkeypatch.setattr(h.adapter, "_resolve_factory", lambda: capture_graph)
            request = history(replace(h.request, on_model_chunk=receive))
            native_input = messages_to_dict([
                HumanMessage(content=request.messages[0]["content"], id="fault-summary-old-user"),
                AIMessage(content=request.messages[1]["content"], id="fault-summary-old-ai",
                    response_metadata={"original_history": "preserved"}),
                HumanMessage(content=request.messages[2]["content"], id="fault-summary-latest-user"),
            ])
            original = deepcopy(native_input)
            request = replace(request, framework_messages=native_input)
            task = asyncio.create_task(execute(h, request))
            try:
                await asyncio.wait_for(arrived.wait(), 15)
                assert stream_metric(ACTIVE, transport=transport) - before_active == 1
                if interruption == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 10)
                else:
                    release.set()
                    with pytest.raises(DeepAgentRuntimeError):
                        await asyncio.wait_for(task, 10)
                snapshot = await h.calls.snapshot(h.binding)
                call, = snapshot.calls
                assert len(sends) == snapshot.reserved_calls == snapshot.unknown_calls == 1
                assert call.intent.purpose == "summary" and call.intent.branch_id == "root"
                assert call.phase == "unknown" and call.usage is None and call.settled_response_id is None
                assert call.outcome_code == ("request_cancelled" if interruption == "cancel" else "provider_request_failed")
                assert snapshot.actual_tokens == 0 and snapshot.charged_tokens == call.intent.reserved_tokens
                assert call.request is not None and not call.response_observations
                saved_request = await objects.read_object_uri(call.request.storage_uri)
                assert saved_request["content"] and native_input == original and not root_chunks
                config = {"configurable": {"thread_id": h.binding.turn_id}}
                graph, saver = graphs[0]
                state = await graph.aget_state(config)
                assert messages_to_dict(state.values["messages"]) == original
                assert state.tasks
                with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pending tasks"):
                    await collect_native_terminal(graph, saver, config)
                assert stream_metric(ACTIVE, transport=transport) == before_active
                assert stream_metric(TOKENS, **labels) == before_tokens
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") == before_count
                (tmp_path / "summary-fault-ledger.json").write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
                replayed = None
                try:
                    with pytest.raises(DeepAgentRuntimeError, match="retry"):
                        replayed = await execute(h, replace(request, continue_from_checkpoint=True))
                finally:
                    current = await graphs[-1][0].aget_state(config)
                    (tmp_path / "replay-diagnostic.json").write_text(json.dumps({
                        "before": {"messages": messages_to_dict(state.values["messages"]),
                            "next": state.next, "tasks": [{"name": item.name, "error": item.error} for item in state.tasks]},
                        "after": {"messages": messages_to_dict(current.values["messages"]),
                            "next": current.next, "tasks": [{"name": item.name, "error": item.error} for item in current.tasks]},
                        "returned": None if replayed is None else {"output_text": replayed.output_text,
                            "messages": replayed.framework_messages, "metadata": replayed.metadata},
                        "ledger": (await h.calls.snapshot(h.binding)).model_dump(mode="json"),
                        "request_count": len(sends)}, indent=2), encoding="utf-8")
                assert len(sends) == 1 and await h.calls.snapshot(h.binding) == snapshot
                graph, saver = graphs[-1]
                again = await graph.aget_state(config)
                assert messages_to_dict(again.values["messages"]) == original
                assert again.tasks and any(item.error for item in again.tasks)
                if interruption == "disconnect":
                    assert again == state  # Preflight must preserve the exact failed checkpoint.
                with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pending tasks"):
                    await collect_native_terminal(graph, saver, config)
                assert await objects.read_object_uri(call.request.storage_uri) == saved_request
                assert stream_metric(ACTIVE, transport=transport) == before_active
                assert stream_metric(TOKENS, **labels) == before_tokens and not root_chunks
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") == before_count
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                drained = await asyncio.to_thread(departed.wait, 5) if sends else True
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()
                assert drained and not server_failures
