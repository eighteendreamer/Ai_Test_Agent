"""Actual persisted child interrupt, ACK events and domain originals."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_message_pending_reader import (
    pending_recovery_sha256, read_pending_message, read_pending_message_in_transaction,
)
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness


@pytest_asyncio.fixture
async def live_model_objects(projection_harness):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService

    objects = ArtifactStorageService(projection_harness.settings)
    objects._rustfs_client().head_bucket(Bucket=projection_harness.settings.storage.rustfs_bucket)
    try:
        yield objects
    finally:
        calls = getattr(projection_harness, "paused_live_calls", None)
        if calls is not None:
            snapshot = await calls.snapshot(projection_harness.binding)
            targets = {call.request.storage_uri for call in snapshot.calls if call.request is not None}
            targets.update(observation.response.storage_uri for call in snapshot.calls
                for observation in call.response_observations)
            for uri in targets:
                await objects.delete_object_uri(uri)
        await objects.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("read_before_pause", "previous_child", "boundary", "second_loss"), [
    pytest.param(False, False, None, None, id="single"),
    pytest.param(True, False, None, None, id="read-then-pause"),
    pytest.param(False, True, None, None, id="completed-then-paused"),
    pytest.param(False, False, "before_model", None, id="user-before-model"),
    pytest.param(False, False, "after_model", "unchanged", id="user-after-model"),
    pytest.param(False, False, "before_model", "audit-drift", id="user-audit-drift"),
    pytest.param(False, False, "after_model", "cold", id="user-cold-workers"),
    pytest.param(False, False, "after_model", "killed", id="user-killed-worker"),
    pytest.param(False, False, "after_model", "ack-1", id="user-applied-ack"),
    pytest.param(False, False, "before_model", "ack-2", id="user-paused-ack"),
    pytest.param(False, False, "after_model", "ack-3", id="user-snapshot-ack"),
    pytest.param(False, False, "after_model", "original-killed", id="user-original-killed"),
    pytest.param(False, False, "after_model", "both-killed", id="user-both-killed"),
    pytest.param(False, False, "after_model", "finish-63", id="user-stage63-all-acks"),
    pytest.param(False, False, "after_model", "finish-64", id="user-stage64-all-acks"),
])
@pytest.mark.skipif(os.getenv("QA_RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires existing RustFS and fixture-owned model evidence objects")
async def test_main_reader_authenticates_persisted_paused_child_domain(
        projection_harness, live_model_objects, tmp_path, monkeypatch, caplog, read_before_pause, previous_child,
        boundary, second_loss):
    from langchain_core.tools import tool
    from langgraph.types import interrupt
    from src.application.deep_agents.result_projection import DeepAgentRuntimeError
    from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy, model_config_fingerprint
    from src.application.models.framework_model_evidence import FrameworkModelEvidence
    from src.application.models.model_runtime_service import ModelRuntimeService
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.runtime.session_event_sink import SessionEventSink
    from src.schemas.framework_graph_input import FrameworkProjectionIdentity
    from src.schemas.framework_model_call import FrameworkModelBudget
    from src.schemas.session import ExecutionRequest, SendMessageRequest, SessionStatus
    from tests.test_framework_approval_runtime import build_runtime
    from tests.test_framework_chat_models import _config, _provider, _reply, _tool_reply
    from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload

    @tool
    def pause_for_review(value: str) -> str:
        """Fixture-owned deterministic child interrupt, with no external side effect."""
        return interrupt({"review_value": value})

    # Keep the actual runtime, SDK, ledger, saver and event writer. Only the
    # provider response and the interrupting tool are fixture-controlled.
    def response(body):
        messages = body["messages"]
        names = {item["function"]["name"] for item in body.get("tools", [])}
        if boundary and ("task" not in names or any(item.get("tool_call_id") == "call-task" for item in messages)):
            return _reply("openai_chat_completions")
        if previous_child and "pause_for_review" in names and "Finish the first task" in json.dumps(messages):
            return _reply("openai_chat_completions")
        if "pause_for_review" in names and read_before_pause and not any(
                item.get("role") == "tool" for item in messages):
            name, arguments = "read_file", {"file_path": "/evidence.txt"}
        elif "pause_for_review" in names:
            name, arguments = "pause_for_review", {"value": "child"}
        elif not any(item.get("role") == "tool" for item in messages):
            name, arguments = "inspect_value", {"value": "A"}
        elif "task" in names:
            if previous_child and not any(item.get("tool_call_id") == "call-previous" for item in messages):
                reply = _tool_reply("openai_chat_completions", tool_calls=[("call-previous", "task",
                    {"description": "Finish the first task", "subagent_type": "code-review-researcher"})])
                reply["id"] = "chatcmpl_previous"
                return reply
            name, arguments = "task", {"description": "Inspect the fixed evidence",
                "subagent_type": "code-review-researcher"}
        else:
            pytest.fail(f"Unexpected fixture tools: {sorted(names)}")
        reply = _tool_reply("openai_chat_completions")
        reply["id"] = f"chatcmpl_{name}"
        reply["choices"][0]["message"]["tool_calls"][0].update(id=f"call-{name}",
            function={"name": name, "arguments": json.dumps(arguments)})
        return reply

    h = projection_harness
    if read_before_pause:
        (tmp_path / "evidence.txt").write_text("fixture-child-read-ok", encoding="utf-8")
    expected_requests = 3 + int(read_before_pause) + 2 * int(previous_child) - int(boundary == "before_model")
    with _provider("openai_chat_completions", response_factory=response) as (url, requests):
        config = _config("openai_chat_completions", url, key="fake")
        await h.tasks.finish(h.owner, status="completed", result_status="completed")
        session = await h.store.get_session(h.session_id)
        session.status = SessionStatus.idle
        await h.store.save_session(session)
        binding_options = {}
        kill_original = second_loss in {"original-killed", "both-killed"}
        cold_workers = kill_original or second_loss in {"cold", "killed", "finish-63", "finish-64"}
        if cold_workers:
            from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

            binding_options["dependency_lock_sha256"] = FrameworkWorkerCapabilities.from_artifact(
                deepagents_available=True).dependency_lock_sha256
        h.binding = make_binding(h.session_id, "paused-child-" + uuid4().hex,
            model_config_fingerprint=model_config_fingerprint(config), **binding_options)
        calls = PostgresFrameworkModelCalls(h.settings)
        await calls.initialize()
        h.paused_live_calls = calls
        h.tables.extend([calls.budgets_table, calls.calls_table, calls.uploads_table])
        budget = FrameworkModelBudget(max_calls=8, max_tokens=500_000,
            deadline_at=datetime.now(timezone.utc) + timedelta(minutes=10),
            model_config_fingerprints={"fake": model_config_fingerprint(config)})
        payload = make_payload().model_copy(update={"content": "Inspect then delegate", "model_key": "fake",
            "context": {"requested_tool_keys": ["inspect_value"], "project_root": str(tmp_path)}})
        message = make_message(h, h.binding).model_copy(update={"content": payload.content,
            "metadata": {"turn_id": h.binding.turn_id, "context_eligible": True, "delivery_status": "delivered"}})
        if kill_original:
            # Keep the bootstrap Turn's outbox intent separate from the target delivery.
            h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:park-child:v2"
        task = await h.tasks.submit_v2(make_command(h, h.binding), payload, message,
            idempotency_key=uuid4().hex, model_budget=budget)
        if kill_original:
            h.calls = calls
            h.effects = []
            build_runtime(h)
            h.settings.deep_agents.pause_requests_enabled = True
            caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
            await _verify_original_worker_loss(h, tmp_path, url, requests, task, caplog,
                kill_successor=second_loss == "both-killed")
            return
        h.owner = await h.tasks.claim(task.id, worker_id="paused-child", expected_binding=h.binding)
        await h.tasks.begin(h.owner, resource_id="paused-child", fencing_token=3)
        await h.tasks.renew_framework_execution(h.owner, 120)
        h.effects = []
        descriptor = h.registry.get("inspect_value").model_copy(update={"permission_level": "safe"})
        h.registry.register_dynamic(descriptor, "inspect_value")
        build_runtime(h, model_call_policy=FrameworkModelCallPolicy(
            calls=calls, model_config_resolver=lambda _key: config,
            evidence=FrameworkModelEvidence(objects=live_model_objects, writes=calls)))
        models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda _key: config), h.settings)
        h.runtime._model_runtime_service = models
        h.runtime._deep_agent_read_only_filesystem_enabled = True
        h.runtime._deep_agent_cognitive_subagents_enabled = True
        if previous_child:
            h.runtime._deep_agent_max_subagent_calls_per_turn = 2
        adapter = h.runtime._deep_agent_bound_runtime_adapter
        adapter._model_resolver = models.resolve_langchain_chat_model
        configure = adapter._configure_harness

        def configure_fixture(*args, **kwargs):
            options, cleanup = configure(*args, **kwargs)
            options["subagents"][0]["tools"] = [pause_for_review]
            return options, cleanup

        if boundary is None:
            monkeypatch.setattr(adapter, "_configure_harness", configure_fixture)
        else:
            from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

            h.settings.deep_agents.pause_requests_enabled = True
            h.runtime._deep_agent_pause_requests_enabled = True
            h.runtime._deep_agent_subagent_pause_enabled = True
            h.runtime._framework_capabilities = FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True)
        session = await h.store.get_session(h.session_id)
        request = ExecutionRequest(session_id=h.session_id, turn_id=h.binding.turn_id,
            trace_id=h.owner.trace_id, user_message=payload.content, normalized_input=payload.content,
            mode_key="default", agent_key="coordinator", model_key="fake", runtime_binding=h.binding,
            context=payload.context)
        stages = FrameworkMessageStages(h.tasks)
        await stages.begin(h.owner.runtime_owner, message_source_manifest(
            session, h.binding, SendMessageRequest.model_validate(h.owner.input),
            modes=h.sessions._mode_registry.list()))
        await stages.freeze_execution(h.owner.runtime_owner, request)
        await stages.submit_runtime(h.owner.runtime_owner)
        identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="paused-assistant",
            snapshot_id="paused-snapshot", snapshot_version=1, snapshot_created_at=datetime(2026, 12, 10))
        sink = SessionEventSink(h.store, h.session_id, capacity=1, fence={}, runtime_owner=h.owner.runtime_owner)
        class BeforePauseProjection(Exception):
            pass

        oracle = []
        pause_events = ("runtime.pause_applied", "turn.paused", "runtime.resumable_snapshot_saved")
        acknowledged = {"ack-1": 1, "ack-2": 2, "ack-3": 3, "finish-64": 1}.get(second_loss, 0)
        persist = sink.persist

        async def stop_after_ack(event):
            await persist(event)
            if event.type == pause_events[acknowledged - 1]:
                raise BeforePauseProjection

        async def capture_before_projection(*args, result, **kwargs):
            oracle.append(result)
            if acknowledged:
                return await original_projection(*args, result=result, **kwargs)
            raise BeforePauseProjection

        async def probe():
            if len(requests) == expected_requests and any(
                    event.type == "graph.subagent_started" for event in await h.store.list_events(h.session_id)):
                assert await h.tasks.pause(h.session_id, reason="hold child " + boundary)
            return await h.tasks.pause_request(h.owner.id)

        original_projection = h.runtime._build_deep_agent_paused_result
        if boundary:
            h.runtime.register_pause_probe(h.session_id, probe)
            monkeypatch.setattr(h.runtime, "_build_deep_agent_paused_result", capture_before_projection)
            if acknowledged:
                monkeypatch.setattr(sink, "persist", stop_after_ack)
        try:
            with framework_owner_scope(h.owner.runtime_owner), pytest.raises(
                    BeforePauseProjection if boundary else DeepAgentRuntimeError):
                await sink.run(h.runtime.execute_turn, session, request, projection_identity=identity,
                    on_graph_input=lambda raw: stages.record_graph_input(h.owner.runtime_owner, raw))
        finally:
            if boundary:
                h.runtime.unregister_pause_probe(h.session_id, probe)
        before_stage = stages.get(h.owner.id, h.session_id)
        before_jobs = [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)]
        before_events = await h.store.list_events(h.session_id)
        before_budget = await calls.snapshot(h.binding)
        before_effects = list(h.effects)
        assert len(requests) == expected_requests and len(before_jobs) == 1
        assert len(before_budget.calls) == expected_requests and all(
            item.phase == "completed" for item in before_budget.calls)
        if read_before_pause:
            assert "fixture-child-read-ok" in json.dumps(requests[-1]["body"]["messages"])
        assert [item.type for item in before_events].count("graph.subagent_paused") == 1
        assert [item.type for item in before_events].count("graph.subagent_completed") == int(previous_child)
        persisted = [item for item in before_events if item.type in pause_events]
        assert tuple(item.type for item in persisted) == pause_events[:acknowledged]
        read = await read_pending_message(h.tasks, h.binding, h.owner.id,
            native_reader=adapter.open_native_reader)
        assert read.execution_authority is False
        assert read.domain_originals["tool_jobs"] == before_jobs
        assert read.domain_originals["model_budget"] == before_budget.model_dump(mode="json")
        assert len(read.domain_originals["tool_materials"]) == 1
        assert [item["type"] for item in read.subagent_events] == ["started", "paused"]
        assert len(requests) == expected_requests and h.effects == before_effects
        assert [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)] == before_jobs
        assert await h.store.list_events(h.session_id) == before_events
        assert stages.get(h.owner.id, h.session_id) == before_stage
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
        from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction

        def transactional_read():
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                configure_runtime_owner_transaction(cur, h.settings)
                return read_pending_message_in_transaction(cur, h.tasks, h.binding, h.owner.id,
                    read.root_native_read.proof.model_dump(mode="json"))

        if boundary:
            from time import monotonic
            from src.application.artifacts.artifact_storage_service import ArtifactStorageService
            from src.application.runtime import framework_native_schema

            builds = {"root": [], "child": []}
            schema = framework_native_schema.native_graph_schema
            clients, responses = [], []
            create_client = ArtifactStorageService._create_rustfs_client
            response_read = FrameworkModelEvidence.read_response_sync

            def count_client(storage):
                clients.append(storage)
                return create_client(storage)

            def count_response(evidence, *args, **kwargs):
                responses.append(evidence)
                return response_read(evidence, *args, **kwargs)

            def count_schema(*args, **kwargs):
                start = monotonic()
                graph = schema(*args, **kwargs)
                builds["root"].append(monotonic() - start)
                child = graph.native_subagent_schema

                def count_child(name):
                    start = monotonic()
                    value = child(name)
                    builds["child"].append(monotonic() - start)
                    return value

                graph.native_subagent_schema = count_child
                return graph

            with monkeypatch.context() as instrument:
                instrument.setattr(framework_native_schema, "native_graph_schema", count_schema)
                instrument.setattr(ArtifactStorageService, "_create_rustfs_client", count_client)
                instrument.setattr(FrameworkModelEvidence, "read_response_sync", count_response)
                start = monotonic()
                assert transactional_read() == read
                assert {key: len(times) for key, times in builds.items()} == {"root": 1, "child": 1}, (
                    monotonic() - start, {key: sum(times) for key, times in builds.items()})
                assert len(responses) == (2 if boundary == "after_model" else 0)
                assert len(clients) == (1 if responses else 0)
                assert all(storage._closed for storage in clients)
        else:
            assert transactional_read() == read
        if boundary:
            from dataclasses import asdict
            from tests.test_framework_approval_recovery import expire

            actual, = oracle
            assert actual.metadata["native_pause"]["boundary"] == boundary
            assert actual.metadata["native_pause"]["schema_version"] == 3
            assert read.domain_originals.get("native_pause_result") == asdict(actual)
            changed = deepcopy(read)
            changed.domain_originals["native_pause_result"]["framework_messages"][-1]["data"]["content"] = "foreign"
            assert pending_recovery_sha256(changed, version=8) != read.original_sha256
            assert [item["id"] for item in read.event_log if item["type"] in pause_events] == [
                item.id for item in persisted]
            await expire(h, h.owner)
            reopened = await read_pending_message(h.tasks, h.binding, h.owner.id,
                native_reader=adapter.open_native_reader)
            assert reopened == read and reopened.execution_authority is False
            from tests.test_framework_approval_recovery import run_delivery

            caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
            if cold_workers:
                h.calls = calls
                h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:park-child:v2"
            successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
                native_reader=adapter.open_native_reader)
            assert successor is not None, [getattr(event, "reason", None) for event in caplog.records
                if event.getMessage() == "framework_message_recovery_not_admitted"]
            admitted = stages.get(h.owner.id, h.session_id)
            link, = admitted.recoveries
            assert admitted.schema_version == (64 if acknowledged else 63) and link.pending_sha256_version == 8
            assert link.native_event_references == [item.model_dump(mode="json") for item in read.event_references]
            if acknowledged:
                from src.runtime.framework_message_pending_reader import pending_recovery_sha256_matches

                assert not pending_recovery_sha256_matches(read, link, stage_schema_version=63)
                assert pending_recovery_sha256_matches(read, link, stage_schema_version=64)
                if acknowledged == 3:
                    _verify_pause_event_drift(h, read, before_stage, persisted)
            assert link.pending_sha256 == read.original_sha256 and link.pending_source == read.source
            assert link.pause_request_sha256 and await h.tasks.pause_request(successor.id) == (True, "hold child " + boundary)
            assert (await h.tasks.ensure_framework_message_recovery(h.owner.id,
                native_reader=adapter.open_native_reader)).id == successor.id
            if cold_workers:
                kill_at = {"cold": None, "killed": "before_child_parking",
                    "finish-63": "after_child_snapshot_event", "finish-64": "after_child_snapshot_event"}[second_loss]
                await _verify_child_workers(h, tmp_path, url, requests, successor, actual, before_jobs,
                    kill_at=kill_at, persisted=persisted, admitted_version=admitted.schema_version)
                return
            if second_loss and not acknowledged:
                claimed = await h.tasks.claim(successor.id, worker_id="lost-before-parking", expected_binding=h.binding)
                await h.tasks.begin(claimed, resource_id="lost-before-parking", fencing_token=4)
                lost = await expire(h, claimed)
                if second_loss == "audit-drift":
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(f"UPDATE {h.settings.database.postgres_event_table} "
                            "SET payload=payload || %s::jsonb WHERE session_id=%s AND type='runtime.pause_requested'",
                            (json.dumps({"foreign": "changed"}), h.session_id))
                        assert cur.rowcount == 1
                successor = await h.tasks.ensure_framework_message_recovery(lost.id,
                    native_reader=adapter.open_native_reader)
                if second_loss == "audit-drift":
                    assert successor is None
                    assert any(getattr(event, "reason", None) == "Native continuation pause audit changed since original admission"
                        for event in caplog.records)
                    assert stages.get(h.owner.id, h.session_id).recoveries == [link]
                    assert len(requests) == expected_requests and h.effects == before_effects
                    return
                assert successor is not None and successor.parent_task_id == lost.id
                assert stages.get(h.owner.id, h.session_id).recoveries[-1].pause_request_sha256 == link.pause_request_sha256
            monkeypatch.setattr(h.runtime, "_build_deep_agent_paused_result", original_projection)

            async def refuse_execution(*args, **kwargs):
                pytest.fail("Recovery may only finish the application pause projection")

            with monkeypatch.context() as guard:
                guard.setattr(h.runtime, "_build_deep_agent_business_tools", refuse_execution)
                guard.setattr(h.runtime, "_prepare_new_deep_agent_state", refuse_execution)
                await run_delivery(h, successor.id)
                parked = await h.tasks.get(successor.id)
                assert (parked.status, parked.result_status) == ("paused", "paused"), parked.error_code
                snapshot = await h.store.get_latest_snapshot(h.session_id)
                assert snapshot.id == identity.snapshot_id and snapshot.stage == "paused"
                assert snapshot.graph_state["pending_turn"]["native_pause"] == actual.metadata["native_pause"]
                assert snapshot.graph_state["framework_messages"] == actual.framework_messages
                await run_delivery(h, successor.id)
                assert await h.store.get_latest_snapshot(h.session_id) == snapshot
            events = await h.store.list_events(h.session_id)
            graph_events = [item for item in events if item.type in pause_events and "step" in item.payload]
            assert tuple(item.type for item in graph_events) == pause_events
            assert graph_events[:acknowledged] == persisted
            assert [item["id"] for item in snapshot.graph_state["event_log"] if item["type"] in pause_events] == [
                item.id for item in graph_events]
            for name in ("runtime.pause_applied", "runtime.resumable_snapshot_saved"):
                assert sum(item.type == name for item in events) == 1, name
            graph_pause, committed_pause = [item for item in events if item.type == "turn.paused"]
            assert graph_pause.payload["boundary"] == boundary
            assert committed_pause.payload["session_status"] == "paused"
            assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
            assert [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)] == before_jobs
            assert len(requests) == expected_requests and h.effects == before_effects
            binding, parent = await h.tasks.get_framework_pause_resume_context(h.session_id, snapshot.id)
            assert binding == h.binding and parent.id == successor.id
            from src.schemas.agent_task import AgentTaskCommandV2
            from src.schemas.session import ResumeSessionRequest

            command = AgentTaskCommandV2(task_id="resume-child-after-loss", operation="manual_resume",
                session_id=h.session_id, turn_id=binding.turn_id, request_id="continue-child", trace_id=parent.trace_id,
                runtime_binding=binding, parent_task_id=parent.id, reference_id=snapshot.id, project_id=parent.project_id)
            resumed = await h.tasks.submit_resume(command, ResumeSessionRequest(reason="continue child",
                client_request_id=command.request_id), idempotency_key=command.request_id)
            await run_delivery(h, resumed.id)
            finished = await h.tasks.get(resumed.id)
            assert (finished.status, finished.result_status) == ("completed", "completed"), finished.error_code
            assert (await h.store.get_latest_snapshot(h.session_id)).stage == "completed"
            await run_delivery(h, resumed.id)
            assert len(requests) == 4 and h.effects == before_effects
            assert await h.tasks.get(successor.id) == parked
            assert [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)] == before_jobs
            return
        assert "native_pause_result" not in read.domain_originals
        child_calls = [call for call in before_budget.calls if call.intent.purpose == "subagent"]
        child_proofs = read.domain_originals["child_model_originals"]
        assert len(child_proofs) == len(child_calls) == 1 + int(read_before_pause) + int(previous_child)
        if previous_child:
            from dataclasses import replace

            sibling, = read.domain_originals["completed_subagents"]
            assert sibling["tool_call_id"] == "call-previous"
            assert sibling["checkpoint_namespace"] != read.child_pending.checkpoint_namespace
            assert child_calls[0].intent.checkpoint_namespace.startswith(sibling["checkpoint_namespace"] + "|model:")
            prior, = read.completed_children
            changed = replace(read, completed_children=(replace(prior, checkpoint_id="foreign"),))
            assert pending_recovery_sha256(changed, version=8) != read.original_sha256
            changed = deepcopy(read)
            changed.completed_children[0].snapshot.values["messages"][-1].content = "foreign"
            assert pending_recovery_sha256(changed, version=8) != read.original_sha256
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                configure_runtime_owner_transaction(cur, h.settings)
                cur.execute(f"UPDATE {h.settings.deep_agents.checkpoint_schema}.checkpoint_writes "
                    "SET task_path=%s WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s "
                    "AND task_id=%s AND channel='messages'", ("foreign", h.binding.thread_id,
                        h.binding.checkpoint_namespace, prior.root_write_checkpoint_id,
                        prior.checkpoint_namespace.removeprefix("tools:")))
                assert cur.rowcount == 1
                try:
                    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="consumed parent task write"):
                        read_pending_message_in_transaction(cur, h.tasks, h.binding, h.owner.id,
                            read.root_native_read.proof.model_dump(mode="json"))
                finally:
                    connection.rollback()
        assert [item["model_attempt_id"] for item in child_proofs] == [
            call.intent.attempt_id for call in child_calls]
        assert len({item["native_message_sha256"] for item in child_proofs}) == len(child_calls)
        child_call, child_proof = child_calls[0], child_proofs[0]
        assert child_proof["model_attempt_id"] == child_call.intent.attempt_id
        assert child_proof["checkpoint_namespace"] == child_call.intent.checkpoint_namespace
        assert len(child_proof["native_message_sha256"]) == 64
        selected_response, = [item for item in child_call.response_observations
            if item.observation_id == child_call.settled_response_id]
        for reference in (child_call.request, selected_response.response):
            loaded = await live_model_objects.read_object_uri(reference.storage_uri)
            await live_model_objects.delete_object_uri(reference.storage_uri)
            try:
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    transactional_read()
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    await read_pending_message(h.tasks, h.binding, h.owner.id,
                        native_reader=adapter.open_native_reader)
                assert await live_model_objects.restore_object_uri_if_absent(
                    reference.storage_uri, content=b'{"corrupted":true}', content_type=loaded["content_type"])
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    transactional_read()
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    await read_pending_message(h.tasks, h.binding, h.owner.id,
                        native_reader=adapter.open_native_reader)
            finally:
                await live_model_objects.delete_object_uri(reference.storage_uri)
                assert await live_model_objects.restore_object_uri_if_absent(
                    reference.storage_uri, content=loaded["content"], content_type=loaded["content_type"])
        from src.runtime.framework_event_completion import read_checkpoint_event_prefix, read_paused_subagent_event_tail
        from src.schemas.framework_graph_input import parse_graph_input_asset

        preparation = parse_graph_input_asset(before_stage.source_manifest["graph_input_asset"])
        tail = read.event_references[len(read.checkpoint_event_prefix.events):]
        assert len(tail) == 2  # Both task lifecycle ACKs follow the root tools checkpoint.
        model_write_drift = None
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            prefix_log = read_checkpoint_event_prefix(cur, h.settings, read.source,
                preparation, read.root_native_read)
            target = tail[-1].event_id
            cur.execute(f"SELECT payload FROM {h.settings.database.postgres_event_table} WHERE id=%s", (target,))
            original_payload = cur.fetchone()["payload"]
            for changed in ("run_id", "tool_call_id", "checkpoint_namespace", "task_path",
                            "step", "envelope", "producer", "missing", "unrelated", "duplicate"):
                payload = deepcopy(original_payload)
                if changed in {"run_id", "tool_call_id", "checkpoint_namespace", "task_path"}:
                    payload["subagent_event"][changed] = "foreign"
                elif changed == "step":
                    payload["step"] += 1
                elif changed == "envelope":
                    payload["persistent_worker"] = True
                elif changed == "producer":
                    payload.setdefault("_harness_context", {})["worker_id"] = "foreign"
                cur.execute("SAVEPOINT paused_tail_drift")
                try:
                    if changed == "missing":
                        cur.execute(f"DELETE FROM {h.settings.database.postgres_event_table} WHERE id=%s", (target,))
                    elif changed == "duplicate":
                        cur.execute(f"INSERT INTO {h.settings.database.postgres_event_table} "
                            "(id,session_id,type,timestamp,payload) "
                            f"SELECT %s,session_id,type,timestamp,payload FROM {h.settings.database.postgres_event_table} "
                            "WHERE id=%s", ("duplicate-" + uuid4().hex, target))
                    else:
                        cur.execute(f"UPDATE {h.settings.database.postgres_event_table} "
                            "SET payload=%s::jsonb,type=%s WHERE id=%s",
                            (json.dumps(payload), "graph.subagent_completed" if changed == "unrelated"
                                else "graph.subagent_paused", target))
                    with pytest.raises((FrameworkMessageStageRecoveryRequired, ValueError)):
                        read_paused_subagent_event_tail(cur, h.settings, read.source,
                            read.checkpoint_event_prefix, read.root_native_read, read.child_pending,
                            prefix_event_log=prefix_log, preparation=preparation)
                finally:
                    cur.execute("ROLLBACK TO SAVEPOINT paused_tail_drift")
                    cur.execute("RELEASE SAVEPOINT paused_tail_drift")
            from src.application.deep_agents.checkpoint_provider import checkpoint_serializer
            model_task_id = child_call.intent.checkpoint_namespace.rsplit("|model:", 1)[-1]
            writes_table = f"{h.settings.deep_agents.checkpoint_schema}.checkpoint_writes"
            cur.execute(f"SELECT checkpoint_ns,checkpoint_id,task_id,idx,channel,type,blob FROM {writes_table} "
                "WHERE thread_id=%s AND task_id=%s AND channel='messages' "
                "ORDER BY checkpoint_id,idx LIMIT 1", (h.binding.thread_id, model_task_id))
            write = cur.fetchone()
            assert write is not None
            serde = checkpoint_serializer()
            value = serde.loads_typed((write["type"], bytes(write["blob"])))
            if isinstance(value, list):
                index = next(i for i, item in enumerate(value) if hasattr(item, "content"))
                value[index] = value[index].model_copy(update={"content": "foreign write"})
            else:
                value = value.model_copy(update={"content": "foreign write"})
            changed_type, changed_blob = serde.dumps_typed(value)
            original_type, original_blob = write["type"], bytes(write["blob"])
            model_write_drift = (writes_table, model_task_id, write["checkpoint_ns"],
                write["checkpoint_id"], write["idx"], write["channel"],
                original_type, original_blob, changed_type, changed_blob)
        writes_table, model_task_id, checkpoint_ns, checkpoint_id, write_index, channel, \
            original_type, original_blob, changed_type, changed_blob = model_write_drift
        def replace_write(cur, value_type, blob):
            cur.execute(f"UPDATE {writes_table} SET type=%s,blob=%s "
                "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s "
                "AND task_id=%s AND idx=%s AND channel=%s",
                (value_type, blob, h.binding.thread_id, checkpoint_ns,
                    checkpoint_id, model_task_id, write_index, channel))
            assert cur.rowcount == 1

        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            replace_write(cur, changed_type, changed_blob)
        try:
            with pytest.raises(FrameworkMessageStageRecoveryRequired):
                transactional_read()
            with pytest.raises(FrameworkMessageStageRecoveryRequired):
                await read_pending_message(h.tasks, h.binding, h.owner.id,
                    native_reader=adapter.open_native_reader)
        finally:
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                replace_write(cur, original_type, original_blob)
        # Change the first task's write during the last response read. The
        # active transaction must see its own update before sealing evidence.
        with postgres_connect(h.settings) as connection, connection.cursor() as cur, monkeypatch.context() as patch:
            configure_runtime_owner_transaction(cur, h.settings)
            original_read = FrameworkModelEvidence.read_response_sync
            observed = []

            def drift_after_read(self, binding, intent, reference):
                payload = original_read(self, binding, intent, reference)
                observed.append(intent.attempt_id)
                if len(observed) == 2 * len(child_calls):
                    replace_write(cur, changed_type, changed_blob)
                return payload

            patch.setattr(FrameworkModelEvidence, "read_response_sync", drift_after_read)
            try:
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    read_pending_message_in_transaction(cur, h.tasks, h.binding, h.owner.id,
                        read.root_native_read.proof.model_dump(mode="json"))
                assert len(observed) == 2 * len(child_calls)
            finally:
                connection.rollback()
        restored = await read_pending_message(h.tasks, h.binding, h.owner.id,
            native_reader=adapter.open_native_reader)
        assert restored.original_sha256 == read.original_sha256
        assert transactional_read() == read
        assert len(requests) == expected_requests and h.effects == before_effects


def _verify_pause_event_drift(h, read, stage, persisted):
    """Change only this fixture's original ACKs and roll back every negative sample."""
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_event_completion import read_paused_subagent_event_tail
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.schemas.framework_graph_input import parse_graph_input_asset

    table = h.settings.database.postgres_event_table
    prefix = read.checkpoint_event_prefix
    preparation = parse_graph_input_asset(stage.source_manifest["graph_input_asset"])
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        for field, index, value in (
            ("checkpoint_id", 0, "foreign"), ("native_task_id", 0, "foreign"),
            ("boundary", 1, "foreign"), ("pause_reason", 1, "foreign"),
            ("_harness_context", 2, {"attempt_id": "foreign"}),
            ("snapshot_stage", 2, "completed"), ("loop_iteration", 2, True),
            ("missing_step", 2, None), ("order", 0, None), ("duplicate", 2, None),
        ):
            cur.execute("SAVEPOINT child_pause_event_drift")
            try:
                event_id = persisted[index].id
                if field == "missing_step":
                    cur.execute(f"UPDATE {table} SET payload=payload - 'step' WHERE id=%s", (event_id,))
                elif field == "order":
                    cur.execute(f"UPDATE {table} SET type='turn.paused' WHERE id=%s", (event_id,))
                elif field == "duplicate":
                    cur.execute(f"INSERT INTO {table} (id,session_id,type,timestamp,payload) "
                        f"SELECT %s,session_id,type,timestamp,payload FROM {table} WHERE id=%s",
                        (uuid4().hex, event_id))
                else:
                    cur.execute(f"UPDATE {table} SET payload=payload || %s::jsonb WHERE id=%s",
                        (json.dumps({field: value}), event_id))
                assert cur.rowcount == 1
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    read_paused_subagent_event_tail(cur, h.settings, read.source, prefix,
                        read.root_native_read, read.child_pending,
                        prefix_event_log=read.event_log[:len(prefix.events)], preparation=preparation)
            finally:
                cur.execute("ROLLBACK TO SAVEPOINT child_pause_event_drift")
                cur.execute("RELEASE SAVEPOINT child_pause_event_drift")


def _verify_recovered_pause_drift(h, stage, lost, successor, observed):
    """Exercise the actual pre-claim verifier on isolated mutations of the committed rows."""
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_recovery import require_message_recovery_claim
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table
    from src.runtime.postgres_runtime_owner import lock_owner_row

    table = h.settings.database.postgres_event_table
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        session = h.tasks._lock_session(cur, h.session_id)
        owner = lock_owner_row(cur, h.settings, h.binding)
        cur.execute(f"SELECT * FROM {h.tasks._tasks} WHERE id=%s FOR UPDATE", (successor.id,))
        row = cur.fetchone()
        assert require_message_recovery_claim(cur, h.tasks, session, h.binding, row, owner) == stage
        for kind in ("writer", "missing_writer", "claim", "admission", "first_digest", "original_row",
                     "pause_audit", "predecessor"):
            cur.execute("SAVEPOINT inherited_pause_drift")
            try:
                if kind == "first_digest":
                    cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=jsonb_set(record,"
                        "'{recoveries,0,pending_sha256}',%s::jsonb) WHERE task_id=%s",
                        (json.dumps("0" * 64), stage.task_id))
                elif kind in {"claim", "admission", "predecessor"}:
                    name, key = (("agent_task.claimed", "owner_epoch") if kind == "claim" else
                        ("framework.message_recover_queued", "native_event_references_sha256"))
                    if kind == "predecessor":
                        key = "predecessor_attempt_id"
                    cur.execute(f"UPDATE {table} SET payload=payload - %s WHERE session_id=%s AND type=%s "
                        "AND payload->>'task_id'=%s", (key, h.session_id, name, lost.id))
                elif kind == "pause_audit":
                    cur.execute(f"UPDATE {table} SET payload=payload - 'runtime_source_transition' "
                        "WHERE session_id=%s AND type='runtime.pause_requested'", (h.session_id,))
                elif kind == "missing_writer":
                    cur.execute(f"UPDATE {table} SET payload=payload - '_harness_context' WHERE id=%s", (observed[-1].id,))
                else:
                    key, value, event = (("worker_id", "foreign", observed[-1]) if kind == "writer"
                        else ("resource_id", "changed", observed[0]))
                    # Legacy callbacks can omit enrichment. A nested jsonb_set on an absent
                    # parent reports a matched row without changing the signed payload.
                    cur.execute(f"UPDATE {table} SET payload=jsonb_set(payload,'{{_harness_context}}',"
                        "COALESCE(payload->'_harness_context','{}'::jsonb) || %s::jsonb) "
                        "WHERE id=%s AND (payload->'_harness_context'->>%s) IS DISTINCT FROM %s "
                        "RETURNING payload->'_harness_context' AS context",
                        (json.dumps({key: value}), event.id, key, value))
                    assert cur.rowcount == 1, kind
                    assert cur.fetchone()["context"][key] == value, kind
                assert cur.rowcount == 1
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    require_message_recovery_claim(cur, h.tasks, session, h.binding, row, owner)
            finally:
                cur.execute("ROLLBACK TO SAVEPOINT inherited_pause_drift")
        connection.rollback()


async def _verify_original_worker_loss(h, tmp_path, url, requests, task, caplog, *, kill_successor):
    """Kill the true producer after its first committed pause event, then reclaim its PEL entry."""
    import asyncio
    import multiprocessing
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.redis_task_worker import RedisTaskWorker
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_graph_input_asset import (
        observe_natural_native_owner_expiry, reap_naturally_expired_native_resources,
    )
    from tests.test_framework_task_control import wait_gate

    h.settings.deep_agents.enabled = True
    h.settings.deep_agents.checkpoint_enabled = True
    h.settings.orchestration = h.settings.orchestration.model_copy(update={
        "turn_execution_lease_seconds": 2, "turn_execution_heartbeat_seconds": .1,
        "resource_default_lease_seconds": 2,
    })
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    assert queue.stream.startswith(h.prefix + ":")
    await queue.connect()
    worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
        args=(h.settings, h.prefix, h.binding, "after_child_pause_applied", "settled-model-continue",
            "inspect_value", True, "openai_chat_completions", url, "original-child-worker"))
    try:
        assert await h.outbox.relay_once(queue) == 1
        worker.start()
        await wait_gate(h.redis, f"{h.prefix}:child-response", 60, process=worker)
        assert len(requests) == 3
        assert await h.tasks.pause(h.session_id, reason="hold child after_model")
        await h.redis.rpush(f"{h.prefix}:child-return", "return")
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 30, process=worker)
        running = await h.tasks.get(task.id)
        assert running.status == "running" and running.attempt_no == 1
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode not in {None, 0}
        await observe_natural_native_owner_expiry(h, running)
        await reap_naturally_expired_native_resources(h)
        oracle = json.loads(await h.redis.get(f"{h.prefix}:child-pause-oracle"))
        assert oracle["native_pause"]["schema_version"] == 3 and oracle["native_pause"]["boundary"] == "after_model"
        persisted = [item for item in await h.store.list_events(h.session_id)
            if item.type in {"runtime.pause_applied", "turn.paused", "runtime.resumable_snapshot_saved"}]
        assert [item.type for item in persisted] == ["runtime.pause_applied"]
        jobs = [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)]
        assert len(jobs) == 1
        pending, = await queue.pending()
        assert pending["consumer"] == "original-child-worker"
        dispatcher = type(h.dispatcher)(h.settings, h.tasks, h.sessions, h.resources,
            framework_native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader,
            framework_capabilities=FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True),
            framework_model_calls=h.calls)
        consumer = "original-child-reclaimer"
        reclaimer = RedisTaskWorker(queue, consumer=consumer, block_ms=1, reclaim_idle_ms=1,
            handler=lambda delivery: dispatcher.handle_v2(delivery, worker_id=consumer))
        assert await reclaimer.run_once() == 1 and not await queue.pending()
        lost = await h.tasks.get(task.id)
        assert lost.status == "recovery_required" and lost.attempt_no == 1
        stage = FrameworkMessageStages(h.tasks).get(task.id, h.session_id)
        read = await read_pending_message(h.tasks, h.binding, task.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader,
            allow_recovery_predecessor=True)
        assert read.domain_originals["native_pause_result"]["framework_messages"] == oracle["framework_messages"]
        assert len(stage.recoveries) == 1, [getattr(item, "reason", None) for item in caplog.records
            if item.getMessage() == "framework_message_recovery_not_admitted"]
        link, = stage.recoveries
        assert link.pending_sha256 == read.original_sha256
        assert stage.schema_version == 65 and link.pending_source.task_id == task.id
        transition = stage.source_manifest["submission_source"]
        assert transition["before_sha256"] == stage.source_manifest["runtime_source_sha256"]
        assert transition["before_sha256"] != transition["after_sha256"]
        audit, = [item for item in await h.store.list_events(h.session_id) if item.type == "runtime.pause_requested"]
        assert transition["after_sha256"] == audit.payload["runtime_source_transition"]["before_sha256"]
        assert link.native_event_references[-1]["event_id"] == persisted[0].id
        successor = await h.tasks.get(link.task_id)
        assert successor.parent_task_id == lost.id
    finally:
        if worker.is_alive():
            worker.terminate()
            await asyncio.to_thread(worker.join, 10)
        await queue.close()
    actual = SimpleNamespace(metadata={"native_pause": oracle["native_pause"]},
        framework_messages=oracle["framework_messages"])
    await _verify_child_workers(h, tmp_path, url, requests, successor, actual, jobs,
        kill_at="after_child_turn_paused" if kill_successor else None, persisted=persisted,
        admitted_version=stage.schema_version)
    assert await h.tasks.get(task.id) == lost


async def _verify_child_workers(h, tmp_path, url, requests, successor, actual, before_jobs, *,
                                kill_at, persisted, admitted_version):
    """Exercise the archived reader and real Redis delivery without sharing the original adapter."""
    import asyncio
    import multiprocessing
    from pathlib import Path

    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_release_archive import archive_release, restore_release
    from src.schemas.agent_task import AgentTaskCommandV2
    from src.schemas.session import ResumeSessionRequest
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import outbox
    from tests.test_framework_model_reader_admission import database_state
    from tests.test_framework_release_workers import run_worker

    # Only the full Session producer consumed a queue entry and counted its actions in Redis.
    original_worker = admitted_version == 65
    h.settings.deep_agents.enabled = True
    h.settings.deep_agents.checkpoint_enabled = True
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    await queue.connect()

    def start_worker(worker_id, pause_at="none"):
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, pause_at, "settled-model-continue",
                "inspect_value", True, "openai_chat_completions", url, worker_id))
        worker.start()
        return worker

    async def deliver(worker_id):
        worker = start_worker(worker_id)
        try:
            await asyncio.to_thread(worker.join, 90)
            assert worker.exitcode == 0, (worker_id, worker.pid, worker.exitcode)
        finally:
            if worker.is_alive():
                worker.terminate()
                await asyncio.to_thread(worker.join, 10)
        assert not await queue.pending()
        assert await h.redis.xlen(queue.stream + ":dead_letter") == 0
        assert await h.redis.get(f"{h.prefix}:framework-effects") == ("1" if original_worker else None)

    async def verify_deferred(version, revision, deliveries):
        consumer = f"stage{version}-reader"
        store, source = tmp_path / f"stage{version}-release", tmp_path / f"stage{version}-source"
        reference = await asyncio.to_thread(archive_release, Path(__file__).resolve().parents[2], store,
            revision=revision)
        manifest = restore_release(store, reference, source)
        capabilities = manifest.environment["worker_capabilities"]
        assert capabilities["message_stage_max_version"] == version
        assert capabilities["dependency_lock_sha256"] == h.binding.dependency_lock_sha256
        before = database_state(h)
        old = await run_worker(h, (store, {"old": (source, reference, manifest)}), "old",
            consumer=consumer, group=queue.group)
        assert old["seen"] == len(deliveries) and old["processed"] == old["executions"] == old["retry_count"] == 0
        assert old["reasons"] == ["framework_message_stage_unavailable"] * len(deliveries)
        pending = await queue.pending()
        assert old["message_id"] == deliveries[-1][0]
        assert [item["message_id"] for item in pending] == [item[0] for item in deliveries]
        assert all(item["consumer"] == consumer for item in pending) and database_state(h) == before

    try:
        assert await h.outbox.relay_once(queue) == 1
        entries = await h.redis.xrange(queue.stream)
        assert len(entries) == (2 if original_worker else 1)
        revision = {63: "0f8872f5297fd4ef439501d45842ea444ec58bb1",
            64: "1cad6ebc1ff0d884a42e41b3e44e2d619dbf246c",
            65: "90aaf114fb5a6e8a48a7c0a81ee58709dd9c35a9"}[admitted_version]
        await verify_deferred(admitted_version - 1, revision, entries[-1:])
        lost = None
        if kill_at:
            from tests.test_framework_graph_input_asset import (
                observe_natural_native_owner_expiry, reap_naturally_expired_native_resources,
            )
            from tests.test_framework_task_control import wait_gate

            h.settings.orchestration = h.settings.orchestration.model_copy(update={
                "turn_execution_lease_seconds": 2, "turn_execution_heartbeat_seconds": .1,
                "resource_default_lease_seconds": 2,
            })
            worker = start_worker("child-parking-writer", kill_at)
            try:
                await wait_gate(h.redis, f"{h.prefix}:control:entered", 60, process=worker)
                active = await h.tasks.get(successor.id)
                assert active.status == "running" and active.attempt_no == 1
                observed = [item for item in await h.store.list_events(h.session_id)
                    if item.type in {"runtime.pause_applied", "turn.paused", "runtime.resumable_snapshot_saved"}]
                assert observed[:len(persisted)] == persisted
                count = {"before_child_parking": 0, "after_child_turn_paused": 2,
                    "after_child_snapshot_event": 3}[kill_at]
                assert [item.type for item in observed] == [
                    "runtime.pause_applied", "turn.paused", "runtime.resumable_snapshot_saved"][:count]
                for item in observed[len(persisted):]:
                    assert item.attempt_id == active.attempt_id and item.worker_id == "child-parking-writer"
                worker.terminate()
                await asyncio.to_thread(worker.join, 10)
                assert worker.exitcode is not None and worker.exitcode != 0
                await observe_natural_native_owner_expiry(h, active)
            finally:
                if worker.is_alive():
                    worker.terminate()
                    await asyncio.to_thread(worker.join, 10)
            await reap_naturally_expired_native_resources(h)
            lost = await h.tasks.claim(successor.id, worker_id="child-expiry-observer", expected_binding=h.binding)
            assert lost.status == "recovery_required" and lost.attempt_no == 1
            if observed:
                after = await read_pending_message(h.tasks, h.binding, lost.reference_id,
                    native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader,
                    allow_recovery_predecessor=True)
                assert [item.event_id for item in after.event_references[-len(observed):]] == [item.id for item in observed]
            successor = await h.tasks.ensure_framework_message_recovery(lost.id,
                native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
            assert successor is not None and successor.parent_task_id == lost.id
            if observed:
                from src.runtime.framework_message_stages import FrameworkMessageStages

                stage = FrameworkMessageStages(h.tasks).get(lost.reference_id, h.session_id)
                first, last = stage.recoveries
                assert first.task_id == lost.id and last.task_id == successor.id
                assert last.pending_sha256 == after.original_sha256 != first.pending_sha256
                boundary = len(first.native_event_references)
                assert last.native_event_references[:boundary] == first.native_event_references
                assert [item["event_id"] for item in last.native_event_references[boundary:]] == [
                    item.id for item in observed[len(persisted):]]
                assert ("submission_source" in stage.source_manifest) == original_worker
                assert first.pending_source == last.pending_source == after.source
                assert first.native_pending_proof == last.native_pending_proof
                assert first.pause_request_sha256 == last.pause_request_sha256
                assert stage.schema_version == 66
                _verify_recovered_pause_drift(h, stage, lost, successor, observed)
            assert await h.outbox.relay_once(queue) == 1
            entries = await h.redis.xrange(queue.stream)
            assert len(entries) == (3 if original_worker else 2)
            if observed:
                await verify_deferred(65, "78854300100f2f8d673e87a6f89bba25f15531d6", entries[-2:])
        await deliver("cold-child-parking")
        parked = await h.tasks.get(successor.id)
        assert (parked.status, parked.result_status, parked.attempt_no) == ("paused", "paused", 1), parked.error_code
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "paused" and snapshot.graph_state["pending_turn"]["native_pause"] == actual.metadata["native_pause"]
        assert snapshot.graph_state["framework_messages"] == actual.framework_messages
        pause_types = ("runtime.pause_applied", "turn.paused", "runtime.resumable_snapshot_saved")
        events = [item for item in await h.store.list_events(h.session_id)
            if item.type in pause_types and "step" in item.payload]
        assert tuple(item.type for item in events) == pause_types
        assert events[:len(persisted)] == persisted
        if kill_at:
            assert events[:len(observed)] == observed
        assert [item["id"] for item in snapshot.graph_state["event_log"] if item["type"] in pause_types] == [
            item.id for item in events]
        assert await h.redis.xrange(queue.stream) == entries and len(requests) == 3
        assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
        assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == ("1" if original_worker else None)
        binding, parent = await h.tasks.get_framework_pause_resume_context(h.session_id, snapshot.id)
        assert parent.id == parked.id and binding == h.binding
        command = AgentTaskCommandV2(task_id="cold-child-continue", operation="manual_resume", session_id=h.session_id,
            turn_id=binding.turn_id, request_id="explicit-child-continue", trace_id=parent.trace_id,
            runtime_binding=binding, parent_task_id=parent.id, reference_id=snapshot.id, project_id=parent.project_id)
        resumed = await h.tasks.submit_resume(command, ResumeSessionRequest(reason="continue child",
            client_request_id=command.request_id), idempotency_key=command.request_id)
        assert await h.outbox.relay_once(queue) == 1
        await deliver("cold-child-continue")
        finished = await h.tasks.get(resumed.id)
        assert (finished.status, finished.result_status) == ("completed", "completed"), finished.error_code
        assert (await h.store.get_latest_snapshot(h.session_id)).stage == "completed"
        await queue.enqueue(outbox(h, parked.id)["payload"])
        await queue.enqueue(outbox(h, finished.id)["payload"])
        await deliver("cold-child-duplicates")
        assert await h.tasks.get(parked.id) == parked and await h.tasks.get(finished.id) == finished
        if lost is not None:
            assert await h.tasks.get(lost.id) == lost
        assert len(requests) == 4 and await h.redis.get(f"{h.prefix}:framework-adapter-calls") == (
            "2" if original_worker else "1")
        assert [item.model_dump(mode="json") for item in await h.jobs.list_jobs(h.session_id)] == before_jobs
    finally:
        await queue.close()
