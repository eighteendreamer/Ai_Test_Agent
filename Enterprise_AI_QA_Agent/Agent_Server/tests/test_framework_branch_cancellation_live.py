"""Faults drain parallel SDK calls without granting replay authority."""
import asyncio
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
from tests.test_framework_branch_stream_performance import branch_reply
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import execute, governed


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires actual RustFS with PG/Redis")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("interruption", ["cancel", "disconnect"])
@pytest.mark.parametrize("completed_child", [False, True], ids=["both-pending", "one-completed"])
async def test_cancel_parallel_children_preserves_exact_original_facts(
        harness, tmp_path, transport, completed_child, interruption):
    from langchain_core.messages import HumanMessage, messages_to_dict

    loop = asyncio.get_running_loop()
    arrived, child_finished = asyncio.Event(), asyncio.Event()
    releases = {name: threading.Event() for name in ("ONE", "TWO")}
    departures = {name: threading.Event() for name in releases}
    arrivals, server_failures, events = [], [], []
    labels = {"source": "native_graph", "transport": transport}
    before_tokens = stream_metric(TOKENS, **labels)
    before_count = stream_metric(OBSERVATIONS, **labels, outcome="measured")
    before_active = stream_metric(ACTIVE, transport=transport)

    def write_body(handler, raw):
        handler.wfile.flush()
        name = next((name for name in releases if f"CHILD_{name}_PRIVATE".encode() in raw), None)
        if name is None:
            handler.wfile.write(raw)
            return
        arrivals.append(name)
        if len(arrivals) == 2:
            loop.call_soon_threadsafe(arrived.set)
        try:
            if not releases[name].wait(15):
                server_failures.append("provider_release_timeout")
                return
            if interruption == "disconnect" and name == "TWO":
                # Announced Content-Length remains intact; this real HTTP
                # connection closes before its body, so the SDK must fail.
                handler.close_connection = True
                return
            try:
                handler.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # Cancellation closes the owned client; the server may still
                # have its already-sent response. No external-stop inference.
                pass
        finally:
            departures[name].set()

    async def branch_event(item):
        events.append(item)
        if item["type"] == "completed":
            child_finished.set()

    with _provider(transport, response_factory=lambda body: branch_reply(transport, body),
            write_body=write_body) as (url, sends):
        async with governed(harness, _config(transport, url)) as h:
            if endpoint := os.getenv("QA_LIVE_RUSTFS_ENDPOINT"):
                h.settings.storage.rustfs_endpoint = endpoint
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            native_input = messages_to_dict([HumanMessage(content="fixture request", id="cancel-parallel-input")])
            request = replace(h.request, read_only_filesystem_enabled=True, cognitive_subagents_enabled=True,
                max_subagent_calls_per_turn=2, context={"project_root": str(tmp_path)},
                framework_messages=native_input, on_subagent_event=branch_event)
            task = asyncio.create_task(execute(h, request))
            try:
                await asyncio.wait_for(arrived.wait(), 15)
                assert sorted(arrivals) == ["ONE", "TWO"]
                assert stream_metric(ACTIVE, transport=transport) - before_active == 2
                if completed_child:
                    releases["ONE"].set()
                    await asyncio.wait_for(child_finished.wait(), 10)
                    assert stream_metric(ACTIVE, transport=transport) - before_active == 1
                if interruption == "cancel":
                    task.cancel()
                    with pytest.raises(asyncio.CancelledError):
                        await asyncio.wait_for(task, 10)
                else:
                    releases["TWO"].set()
                    with pytest.raises(DeepAgentRuntimeError):
                        await asyncio.wait_for(task, 10)
                snapshot = await h.calls.snapshot(h.binding)
                assert len(sends) == snapshot.reserved_calls == 3
                children = [call for call in snapshot.calls if call.intent.purpose == "subagent"]
                assert len(children) == len({call.intent.branch_id for call in children}) == 2
                assert all(call.intent.parent_branch_id == "root" for call in children)
                unknown = [call for call in children if call.phase == "unknown"]
                assert len(unknown) == snapshot.unknown_calls == (1 if completed_child else 2)
                assert all(call.usage is None
                    and call.settled_response_id is None and not call.response_observations for call in unknown)
                assert sorted(call.outcome_code for call in unknown) == (
                    ["request_cancelled"] * len(unknown) if interruption == "cancel" else
                    (["provider_request_failed"] if completed_child else ["provider_request_failed", "request_cancelled"]))
                completed = [call for call in snapshot.calls if call.phase == "completed"]
                assert len(completed) == (2 if completed_child else 1)
                assert snapshot.actual_tokens == (20 if completed_child else 10)
                assert snapshot.charged_tokens == snapshot.actual_tokens + sum(call.intent.reserved_tokens for call in unknown)
                assert stream_metric(ACTIVE, transport=transport) == before_active
                assert stream_metric(TOKENS, **labels) - before_tokens == (6 if completed_child else 3)
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") - before_count == len(completed)
                # BaseTool.arun sends on_tool_error for a failed HTTP request.
                # Cancelling the sibling does not turn it into another failed tool.
                expected = {"branch-0": ["started"], "branch-1": ["started"]}
                if completed_child:
                    expected["branch-0"].append("completed")
                if interruption == "disconnect":
                    expected["branch-1"].append("failed")
                assert {item["tool_call_id"] for item in events} == set(expected)
                assert len({item["run_id"] for item in events}) == 2
                for tool_call_id, phases in expected.items():
                    branch = [item for item in events if item["tool_call_id"] == tool_call_id]
                    assert [item["type"] for item in branch] == phases
                    assert branch[0]["name"] == "code-review-researcher"
                    assert branch[0]["run_id"] and branch[0]["parent_run_id"]
                    assert branch[0]["checkpoint_namespace"] and branch[0]["task_path"]
                    assert branch == [{**branch[0], "type": phase} for phase in phases]
                originals = []
                for call in completed:
                    selected, = [row for row in call.response_observations if row.observation_id == call.settled_response_id]
                    saved = await evidence.read_response(h.binding, call.intent, selected.response)
                    assert saved["observations"]["stream_performance_v1"]["output_tokens"] == 3
                    assert len(call.wire_observations) == 1
                    originals.append((call, selected, saved))
                (tmp_path / "cancelled-root-ledger.json").write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
                # The checkpoint retains the original parallel tool requests.
                # Neither completed nor unknown children gain resend permission.
                with pytest.raises(DeepAgentRuntimeError, match="retry"):
                    await execute(h, replace(request, continue_from_checkpoint=True))
                assert len(sends) == 3 and await h.calls.snapshot(h.binding) == snapshot
                assert stream_metric(ACTIVE, transport=transport) == before_active
                assert stream_metric(TOKENS, **labels) - before_tokens == (6 if completed_child else 3)
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") - before_count == len(completed)
                for call, selected, saved in originals:
                    assert await evidence.read_response(h.binding, call.intent, selected.response) == saved
            finally:
                for release in releases.values():
                    release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                drained = [await asyncio.to_thread(departures[name].wait, 5) for name in arrivals]
                (tmp_path / "provider-requests.json").write_text(json.dumps(sends, indent=2), encoding="utf-8")
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()
                assert all(drained) and not server_failures
