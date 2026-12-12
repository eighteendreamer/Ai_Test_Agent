"""Application commit evidence, not a checkpoint or a snapshot, permits ACK recovery."""
from __future__ import annotations

from datetime import datetime, timezone
import asyncio
import json
import multiprocessing
from uuid import uuid4

import pytest
import pytest_asyncio
from langgraph.graph import END, START, StateGraph
from pydantic import ValidationError

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.execution_context import current_framework_owner
from src.runtime.framework_message_stages import FrameworkMessageStages
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.schemas.framework_approval import approval_value_hash
from src.schemas.tool_job import ToolJobRecord, ToolJobStatus
from src.schemas.session import SessionSnapshot
from tests.test_agent_task_dispatch import harness
from tests.test_framework_model_admission import admission
from tests.test_framework_message_recovery import isolate_recovery_stores, outbox, runtime_submitted
from tests.test_framework_message_stages import run, selected, stage
from tests.test_framework_model_calls import intent, usage


def worker_waiting_after_application_commit(settings_data, config_data, prefix, gate, window="after_commit", evidence_root=None,
    audit_event=None, structured_output_enabled=False):
    """Real SDK/Deep Agents Worker paused at an explicit application boundary."""
    from redis.asyncio import Redis
    from src.core.config import Settings
    from src.schemas.model_config import ModelConfigRecord
    from src.application.models.model_runtime_service import ModelRuntimeService
    from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
    from src.application.runtime.runtime_service import RuntimeService
    from src.registry.tools import ToolRegistry
    from src.registry.skills import SkillRegistry
    from src.runtime.control import RuntimeControlRegistry
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.test_agent_task_dispatch import build_services

    async def work():
        settings = Settings.model_validate(settings_data)
        config = ModelConfigRecord.model_validate(config_data)
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix, client=redis)
        await resources.connect()

        class Registry:
            def get_runtime_config(self, key):
                assert key == config.key
                return config

        calls = PostgresFrameworkModelCalls(settings)
        models = ModelRuntimeService(Registry(), settings)
        provider = DeepAgentCheckpointProvider(settings)
        evidence = None
        if evidence_root is not None:
            from src.application.models.framework_model_evidence import FrameworkModelEvidence
            from tests.test_framework_terminal_gap import LocalModelObjects

            evidence = FrameworkModelEvidence(objects=LocalModelObjects(evidence_root))
        adapter = DeepAgentRuntimeAdapter(model_resolver=models.resolve_langchain_chat_model,
            checkpointer_factory=provider.open,
            skill_registry=SkillRegistry(),
            model_call_policy=FrameworkModelCallPolicy(calls=calls, model_config_resolver=models.get_model_config, evidence=evidence))
        runtime = RuntimeService(graph=None, model_runtime_service=models, tool_runtime_service=object(),
            tool_registry=ToolRegistry(), runtime_control=RuntimeControlRegistry(), deep_agent_enabled=True,
            deep_agent_bound_runtime_adapter=adapter,
            deep_agent_read_only_filesystem_enabled=window in {"after_graph_events", "after_subagent_event_completion", "after_subagent_graph_return"},
            deep_agent_cognitive_subagents_enabled=window in {"after_graph_events", "after_subagent_event_completion", "after_subagent_graph_return"},
            deep_agent_structured_output_enabled=structured_output_enabled)
        _, tasks, sessions, _ = build_services(settings, runtime, resources)
        if audit_event is not None:
            from src.runtime.session_event_sink import SessionEventSink

            persist = SessionEventSink.persist

            async def pause_audit(sink, event):
                if event.type == "graph.subagent_" + audit_event:
                    await redis.rpush(gate + ":audit", event.model_dump_json())
                    assert await redis.blpop(gate + ":audit-release", timeout=60), "Audit ACK gate was not released"
                await persist(sink, event)

            SessionEventSink.persist = pause_audit
        if window == "after_graph_events":
            sessions._event_buffer_capacity = 1

        async def pause(*args, **kwargs):
            marker = {"before_finalization": "runtime-result-frozen", "after_snapshot": "snapshot-committed",
                "after_snapshot_event": "snapshot-event-committed",
                "after_observation_row": "observation-row-committed",
                "after_turn_memory_row": "turn-memory-row-committed",
                "before_final_session": "finalization-prepared",
                "before_post_commit_effect": "application-committed-before-effect",
                "after_commit": "application-committed"}[window]
            await redis.rpush(gate, marker)
            await asyncio.Event().wait()

        if window in {"before_final_session", "inside_final_transaction"}:
            from src.schemas.session import ChatMessage, MessageRole, VerificationResult, VerificationStatus

            # The real graph/SDK finishes; only application projection samples
            # are injected. This is not an assertion about a domain Runner.
            execute = runtime._execute_turn
            async def execute_with_finalization(*args, **kwargs):
                result = await execute(*args, **kwargs)
                result.tool_messages = [ChatMessage(id=prefix + "-tool", role=MessageRole.tool,
                    content="controlled tool projection", created_at=datetime.utcnow(),
                    metadata={"turn_id": result.state["turn_id"], "tool_call_id": "controlled-call"})]
                return result
            runtime._execute_turn = execute_with_finalization
            def verification(**kwargs):
                return [VerificationResult(id=prefix + "-verification", session_id=kwargs["session_id"],
                    turn_id=kwargs["turn_id"], trace_id=kwargs["trace_id"], verifier="fixture",
                    status=VerificationStatus.not_run, summary="No assertion means not_run", created_at=datetime.utcnow())]
            sessions._verification_service.build_results = verification
            if window == "before_final_session":
                sessions._store.save_session_with_events = pause
            else:
                import threading
                import src.runtime.framework_application_projection as projections
                from redis import Redis as SyncRedis

                record = projections.record_application_commit
                def record_and_pause(*args, **kwargs):
                    record(*args, **kwargs)
                    # Signal from the sync DB thread without sharing the
                    # asyncio client or waiting for the transaction to commit.
                    with SyncRedis.from_url(settings.database.redis_url) as signal:
                        signal.rpush(gate, "finalization-uncommitted")
                    threading.Event().wait()
                projections.record_application_commit = record_and_pause
        elif window in {"after_event_completion", "after_subagent_event_completion"}:
            execute_runtime = runtime._execute_deep_agent_turn
            async def collection_completed(*args, **kwargs):
                result = await execute_runtime(*args, **kwargs)
                if window == "after_subagent_event_completion":
                    from src.schemas.framework_runtime_result import FrameworkRuntimeResult
                    await redis.set(gate + ":oracle", FrameworkRuntimeResult.from_result(result).model_dump_json())
                await redis.rpush(gate, json.dumps(result.state["model_response_summary"]["native_terminal"]))
                await asyncio.Event().wait()
            runtime._execute_deep_agent_turn = collection_completed
        elif window in {"after_graph_return", "after_graph_events", "after_subagent_graph_return"}:
            captured = {}
            if window == "after_graph_events":
                execute_turn = runtime._execute_deep_agent_turn
                async def capture_state(*args, **kwargs):
                    captured["state"] = kwargs["state"]
                    return await execute_turn(*args, **kwargs)
                runtime._execute_deep_agent_turn = capture_state
            execute = adapter.execute
            async def graph_returned(*args, **kwargs):
                result = await execute(*args, **kwargs)
                if window == "after_subagent_graph_return":
                    await redis.set(gate + ":adapter", json.dumps({"output_text": result.output_text,
                        "framework_messages": result.framework_messages, "subagent_events": result.subagent_events,
                        "metadata": result.metadata}))
                if window == "after_graph_events":
                    import inspect

                    # Controlled callback burst AFTER the real graph returns;
                    # not proof that eight real subagents ran. No await between
                    # callbacks in the old sync path: it overflows capacity1.
                    request = args[0]
                    for number in range(4):
                        for event_type in ("started", "completed"):
                            item = {"type": event_type, "name": "code-review-researcher",
                                "run_id": "controlled-child-" + str(number), "parent_run_id": "controlled-parent"}
                            pending = request.on_subagent_event(item)
                            if inspect.isawaitable(pending):
                                await pending
                    await redis.set(gate + ":event-log", json.dumps(captured["state"]["event_log"]))
                await redis.rpush(gate, json.dumps(result.metadata["native_terminal"]))
                await asyncio.Event().wait()
            adapter.execute = graph_returned
        elif window == "before_finalization":
            sessions._finalize_runtime_result = pause
        elif window == "after_snapshot":
            save_snapshot = sessions._store.save_snapshot

            async def save_and_pause(*args, **kwargs):
                actual = await save_snapshot(*args, **kwargs)
                await pause()
                return actual

            sessions._store.save_snapshot = save_and_pause
        elif window == "after_snapshot_event":
            append_event = sessions._store.append_event

            async def append_and_pause(session_id, event, **kwargs):
                await append_event(session_id, event, **kwargs)
                if event.type == "snapshot.saved":
                    await pause()

            sessions._store.append_event = append_and_pause
        elif window == "after_observation_row":
            from src.application.context.memory_runtime_service import MemoryRuntimeService
            from src.application.context.observation_runtime_service import ObservationRuntimeService
            from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore

            # Controlled projection input after the real SDK/graph returns;
            # this is not evidence of a real domain tool/Runner execution.
            execute = runtime._execute_turn
            async def execute_with_observation(*args, **kwargs):
                result = await execute(*args, **kwargs)
                result.state["tool_results"] = [{"tool_key": "fixture-reader", "status": "completed",
                    "call_id": key, "summary": "original " + key, "output": {"text": key}} for key in ("A", "B")]
                return result
            runtime._execute_turn = execute_with_observation
            memory = PostgresVectorMemoryStore(settings)
            await memory.initialize()
            sessions._memory_runtime_service = MemoryRuntimeService(memory)
            sessions._observation_runtime_service = ObservationRuntimeService()
            write = memory.write
            async def write_and_pause(*args, **kwargs):
                actual = await write(*args, **kwargs)
                await pause()
                return actual
            memory.write = write_and_pause
        elif window == "after_turn_memory_row":
            from src.application.context.memory_runtime_service import MemoryRuntimeService
            from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore

            memory = PostgresVectorMemoryStore(settings)
            await memory.initialize()
            sessions._memory_runtime_service = MemoryRuntimeService(memory)
            write = memory.write

            async def write_and_pause(*args, **kwargs):
                actual = await write(*args, **kwargs)
                await pause()
                return actual

            memory.write = write_and_pause
        elif window == "before_post_commit_effect":
            sessions._run_post_commit_effect = pause
        elif window == "after_commit":
            FrameworkMessageStages.projected = pause
        elif window == "after_projected":
            projected = FrameworkMessageStages.projected

            async def projected_then_pause(*args, **kwargs):
                await projected(*args, **kwargs)
                await redis.rpush(gate, "stage-projected")
                await asyncio.Event().wait()

            FrameworkMessageStages.projected = projected_then_pause
        elif window == "complete":
            pass  # Normal Worker path: no fault or projection sample injected.
        else:
            raise ValueError(f"Unknown application fault window: {window}")
        dispatcher = AgentTaskDispatcher(settings, tasks, sessions, resources, framework_model_calls=calls,
            framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True))
        queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
            group="projection-kill", client=redis)
        await queue.connect()

        async def handle(item):
            await dispatcher.handle_v2(item, worker_id="projection-killed")

        await RedisTaskWorker(queue, consumer="projection-killed", handler=handle, block_ms=0).run_once()

    asyncio.run(work())


@pytest_asyncio.fixture
async def projection(admission, monkeypatch):
    h = admission
    h.provider = DeepAgentCheckpointProvider(h.settings)
    execute = h.runtime.execute_turn
    h.native_runs = 0
    h.model_phase = None
    h.output_text = "worker-result"

    async def execute_native(session, request, **kwargs):
        if h.model_phase is not None:
            owner = current_framework_owner()
            call = intent(position_version=1)
            await h.calls.prepare_initial(owner, call)
            if h.model_phase != "ready":
                await h.calls.start(owner, call.attempt_id)
            if h.model_phase == "completed":
                await h.calls.complete(owner, call.attempt_id, usage=usage())
            elif h.model_phase == "unknown":
                await h.calls.mark_unknown(owner, call.attempt_id, code="injected_unknown")
        async with h.provider.open(owner=current_framework_owner()) as saver:
            builder = StateGraph(dict)
            builder.add_node("finish", lambda value: {"answer": "worker-result"})
            builder.add_edge(START, "finish")
            builder.add_edge("finish", END)
            graph = builder.compile(checkpointer=saver)
            config = {"configurable": {"thread_id": request.turn_id}}
            await graph.ainvoke({"answer": ""}, config=config, durability="sync")
            assert (await graph.aget_state(config)).next == ()
            h.native_runs += 1
        result = await execute(session, request, **kwargs)
        result.output_text = h.output_text
        if not h.output_text:
            result.snapshot.graph_state["final_response"] = "not the committed output projection"
        result.snapshot.graph_state.update(context_bundle={"runtime_binding": request.runtime_binding.model_dump(mode="json")})
        result.state["context_bundle"] = dict(result.snapshot.graph_state["context_bundle"])
        return result

    monkeypatch.setattr(h.runtime, "execute_turn", execute_native)
    try:
        yield h
    finally:
        await h.provider.close()
        assert h.settings.deep_agents.checkpoint_schema == h.prefix + "_checkpoints"
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")


@pytest_asyncio.fixture
async def projection_jobs(projection):
    h = projection
    h.settings.database.postgres_tool_artifact_table = h.prefix + "_artifacts"
    h.jobs = PostgresToolJobStore(h.settings)
    await h.jobs.initialize()
    now = datetime.now(timezone.utc)
    h.job = ToolJobRecord(id=uuid4().hex, session_id=h.session_id, turn_id=h.binding.turn_id,
        trace_id="projection-trace", call_id="projection-call", tool_key="read-fixture", tool_name="Read fixture",
        status=ToolJobStatus.completed, created_at=now, updated_at=now, output_payload={"text": "known result"})
    await h.jobs.save_job(h.job)
    h.job = await h.jobs.get_job(h.job.id)
    try:
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE {h.settings.database.postgres_tool_artifact_table}")
            cur.execute(f"DROP TABLE {h.settings.database.postgres_tool_job_table}")


async def committed_before_stage_ack(h, monkeypatch):
    original = await selected(h)
    projected = FrameworkMessageStages.projected

    async def lose_ack(*args, **kwargs):
        raise ConnectionError("injected loss after application commit before stage ACK")

    with monkeypatch.context() as patch:
        patch.setattr(FrameworkMessageStages, "projected", lose_ack)
        with pytest.raises(ConnectionError, match="before stage ACK"):
            await run(h, original)
    assert FrameworkMessageStages.projected is projected
    assert (await stage(h, original)).phase == "runtime_submitted"
    assert await h.store.renew_turn_execution(h.session_id, original.lease_token, 0)
    terminal = await h.tasks.claim(original.id, worker_id="projection-expiry", expected_binding=h.binding)
    assert terminal.status == "recovery_required"
    return original, await h.tasks.get(original.id)


def legacy_application_commit_stage(saved, schema_version):
    """Recreate application-only historical formats in isolated fixtures."""
    from src.runtime.framework_message_stages import validate_message_stage

    removed = {"post_commit_memory_execution", "application_projection_commit"}
    if schema_version < 26:
        removed.add("post_commit_memory_plan")
    if schema_version < 25:
        removed.add("post_commit_memory_intent")
    manifest = {key: value for key, value in saved.source_manifest.items() if key not in removed}
    if schema_version >= 26 and schema_version < 30:
        # Before 62772358b, the same frozen request policy used plan v1.
        plan = dict(manifest["post_commit_memory_plan"])
        plan["schema_version"] = 1
        plan["asset_sha256"] = approval_value_hash(
            {key: value for key, value in plan.items() if key != "asset_sha256"})
        manifest["post_commit_memory_plan"] = plan
    proof = {**saved.source_manifest["application_projection_commit"], "source_sha256": approval_value_hash(manifest)}
    manifest["application_projection_commit"] = proof
    return validate_message_stage(saved.model_copy(update={"schema_version": schema_version,
        "source_manifest": manifest, "source_sha256": approval_value_hash(manifest)}).model_dump())


@pytest.mark.asyncio
@pytest.mark.parametrize("model_phase", [None, "completed"])
async def test_native_checkpoint_and_committed_application_recover_without_reexecuting(projection_jobs, monkeypatch, model_phase):
    h = projection_jobs
    h.model_phase = model_phase
    original, terminal = await committed_before_stage_ack(h, monkeypatch)
    before = await h.store.get_session(h.session_id)
    events = await h.store.list_events(h.session_id)
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    assert successor is not None
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    await h.dispatcher.handle_v2(QueuedTask("projection-recovery", outbox(h, successor.id)["payload"]),
        worker_id="projection-replacement")
    assert (await h.tasks.get(successor.id)).status == "completed"
    assert await h.tasks.get(original.id) == terminal
    saved = await stage(h, original)
    assert saved.phase == "projected" and saved.schema_version == 30
    assert saved.source_manifest["post_commit_memory_intent"]["source_snapshot_id"] == saved.source_manifest["application_projection_commit"]["snapshot_id"]
    after = await h.store.get_session(h.session_id)
    assert after.status.value == "completed" and after.metadata["control"]["control_state"] == "completed"
    def transcript(messages):
        values = [item.model_dump(mode="json") for item in messages]
        for value in values:
            value["metadata"].pop("delivery_status", None)
        return values
    assert transcript(after.messages) == transcript(before.messages)
    assert h.native_runs == 1 and len(h.runtime.calls) == 1
    assert len([e for e in events if e.type == "turn.completed"]) == 1
    assert len([e for e in await h.store.list_events(h.session_id) if e.type == "turn.completed"]) == 1
    assert await h.jobs.get_job(h.job.id) == h.job
    calls = await h.calls.snapshot(h.binding)
    if model_phase is not None:
        assert calls.calls[0].phase == "completed" and calls.calls[0].settled_response_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["ready", "invoking", "unknown"])
async def test_unsettled_model_does_not_commit_completed_application(projection, phase):
    h = projection
    h.model_phase = phase
    task = await selected(h)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unsettled model"):
        await run(h, task)
    assert "application_projection_commit" not in (await stage(h, task)).source_manifest
    saved = await h.store.get_session(h.session_id)
    assert len(saved.messages) == 1
    assert not any(e.type == "turn.completed" for e in await h.store.list_events(h.session_id))


@pytest.mark.asyncio
async def test_a_snapshot_without_application_commit_cannot_authorize_projection_recovery(admission):
    h = admission
    original = await runtime_submitted(h)
    snapshot = SessionSnapshot(id="incomplete-application-snapshot", session_id=h.session_id, version=1,
        stage="completed", created_at=datetime.now(timezone.utc), graph_state={"turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")}})
    await h.store.save_snapshot(h.session_id, snapshot, turn_lease_token=original.lease_token)
    assert await h.store.renew_turn_execution(h.session_id, original.lease_token, 0)
    await h.tasks.claim(original.id, worker_id="snapshot-only-expiry", expected_binding=h.binding)
    assert await h.tasks.ensure_framework_message_recovery(original.id) is None


@pytest.mark.asyncio
async def test_receipt_failure_rolls_back_session_messages_and_completion_events(projection, monkeypatch):
    import src.runtime.framework_application_projection as commits

    h = projection
    task = await selected(h)
    original = commits.record_application_commit

    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise ConnectionError("injected failure after receipt SQL before commit")

    with monkeypatch.context() as patch:
        patch.setattr(commits, "record_application_commit", fail)
        with pytest.raises(ConnectionError, match="before commit"):
            await run(h, task)
    saved = await h.store.get_session(h.session_id)
    assert len(saved.messages) == 1 and saved.status.value != "completed"
    assert "application_projection_commit" not in (await stage(h, task)).source_manifest
    assert not any(e.type == "turn.completed" for e in await h.store.list_events(h.session_id))
    # The earlier snapshot is deliberately a separate transaction, not proof.
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_snapshot_table} WHERE session_id=%s",
            (h.session_id,))
        assert cur.fetchone()["n"] == 1
    assert await h.store.renew_turn_execution(h.session_id, task.lease_token, 0)
    await h.tasks.claim(task.id, worker_id="rollback-expiry", expected_binding=h.binding)
    # A rolled-back final transaction is not an A1 proof. The separately
    # frozen original result now authorizes A2 finalization, not graph replay.
    successor = await h.tasks.ensure_framework_message_recovery(task.id)
    assert successor is not None
    assert (await stage(h, task)).recoveries[-1].resume_phase == "finalizing"
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    await h.dispatcher.handle_v2(QueuedTask("rollback-finalization", outbox(h, successor.id)["payload"]),
        worker_id="rollback-successor")
    assert (await h.tasks.get(successor.id)).status == "completed"
    assert h.native_runs == 1 and len(h.runtime.calls) == 1
    assert len([e for e in await h.store.list_events(h.session_id) if e.type == "turn.completed"]) == 1


@pytest.mark.asyncio
async def test_stale_owner_cannot_repeat_application_commit_after_takeover(projection, monkeypatch):
    from copy import deepcopy

    h = projection
    captured = []
    save = h.store.save_session_with_events

    async def capture(session, events, **kwargs):
        if kwargs.get("framework_projection") is not None:
            captured.append((deepcopy(session), deepcopy(events), kwargs))
        return await save(session, events, **kwargs)

    monkeypatch.setattr(h.store, "save_session_with_events", capture)
    original, _ = await committed_before_stage_ack(h, monkeypatch)
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    claimed = await h.tasks.claim(successor.id, worker_id="new-owner", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="new-owner", fencing_token=2)
    before = await h.store.get_session(h.session_id)
    session, events, kwargs = captured[0]
    with pytest.raises(ContinuationLeaseLostError):
        await save(session, events, **kwargs)
    assert await h.store.get_session(h.session_id) == before
    assert h.native_runs == 1


def drift(h, saved, kind):
    proof = saved.source_manifest["application_projection_commit"]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if kind == "snapshot":
            cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=graph_state || %s::jsonb WHERE id=%s",
                (json.dumps({"final_response": "changed"}), proof["snapshot_id"]))
        elif kind == "snapshot_header":
            cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET version=version+100 WHERE id=%s", (proof["snapshot_id"],))
        elif kind == "message":
            cur.execute(f"UPDATE {h.settings.database.postgres_message_table} SET content='changed' WHERE id=%s",
                (proof["output_message_id"],))
        elif kind == "event":
            cur.execute(f"DELETE FROM {h.settings.database.postgres_event_table} WHERE id=%s", (next(iter(proof["event_hashes"])),))
        elif kind == "tool":
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET output_payload='{{\"changed\":true}}' WHERE id=%s",
                (h.job.id,))
        elif kind == "tool_attempt":
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET attempt=attempt+1 WHERE id=%s", (h.job.id,))
        elif kind == "model":
            cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{outcome_code}}','\"changed\"') WHERE binding_id=%s",
                (h.binding.binding_id,))
        elif kind == "verification":
            cur.execute(f"UPDATE {h.settings.database.postgres_session_table} SET metadata=jsonb_set(metadata,'{{verification_results}}',%s::jsonb) WHERE id=%s",
                (json.dumps([{"id": "changed", "turn_id": h.binding.turn_id}]), h.session_id))
        elif kind == "receipt":
            manifest = dict(saved.source_manifest)
            manifest["application_projection_commit"] = {**proof, "task_id": "foreign-task"}
            changed = saved.model_copy(update={"source_manifest": manifest, "source_sha256": approval_value_hash(manifest)})
            cur.execute(f"UPDATE {h.tasks._tasks}_message_stage SET record=%s::jsonb WHERE task_id=%s",
                (changed.model_dump_json(), saved.task_id))
        else:
            raise AssertionError(kind)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["snapshot", "snapshot_header", "message", "event", "tool", "tool_attempt", "model", "verification", "receipt"])
async def test_changed_commit_facts_reject_recovery_without_new_execution(projection_jobs, monkeypatch, kind):
    h = projection_jobs
    h.model_phase = "completed"
    task, terminal = await committed_before_stage_ack(h, monkeypatch)
    drift(h, await stage(h, task), kind)
    assert await h.tasks.ensure_framework_message_recovery(task.id) is None
    assert await h.tasks.get(task.id) == terminal
    assert h.native_runs == 1 and len(h.runtime.calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "running", "waiting_approval", "cancelled"])
async def test_non_settled_or_cancelled_tool_cannot_create_completed_receipt(projection_jobs, status):
    h = projection_jobs
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET status=%s WHERE id=%s", (status, h.job.id))
    task = await selected(h)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unsettled tool"):
        await run(h, task)
    assert "application_projection_commit" not in (await stage(h, task)).source_manifest
    assert len((await h.store.get_session(h.session_id)).messages) == 1


@pytest.mark.asyncio
async def test_commit_is_rechecked_after_successor_publication_before_claim(projection_jobs, monkeypatch):
    h = projection_jobs
    original, _ = await committed_before_stage_ack(h, monkeypatch)
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    drift(h, await stage(h, original), "tool")
    rejected = await h.tasks.claim(successor.id, worker_id="drifted", expected_binding=h.binding)
    assert rejected.status == "recovery_required"
    current = await h.tasks.get(successor.id)
    assert current.attempt_no == 0
    assert h.native_runs == 1


@pytest.mark.asyncio
async def test_loaded_projection_is_rechecked_in_the_stage_ack_transaction(projection_jobs, monkeypatch):
    import src.runtime.framework_application_projection as commits

    h = projection_jobs
    original, _ = await committed_before_stage_ack(h, monkeypatch)
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    claimed = await h.tasks.claim(successor.id, worker_id="changed-after-read", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="changed-after-read", fencing_token=2)
    load = commits.load_committed_projection

    async def change_after_read(*args):
        result = await load(*args)
        drift(h, await stage(h, original), "message")
        return result

    monkeypatch.setattr(commits, "load_committed_projection", change_after_read)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="transcript changed"):
        await run(h, claimed)
    assert (await stage(h, original)).phase == "runtime_submitted"
    assert h.native_runs == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("empty_output", [False, True])
async def test_exact_output_survives_store_restart_duplicate_delivery_and_second_owner_loss(projection, monkeypatch, empty_output):
    from src.runtime.postgres_session_store import PostgresSessionStore
    from tests.test_agent_task_dispatch import build_services

    h = projection
    h.output_text = "" if empty_output else "worker-result"
    original, terminal = await committed_before_stage_ack(h, monkeypatch)
    saved = await stage(h, original)
    proof = saved.source_manifest["application_projection_commit"]
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    old = await h.tasks.claim(successor.id, worker_id="lost-again", expected_binding=h.binding)
    await h.tasks.begin(old, resource_id="lost-again", fencing_token=2)
    assert await h.store.renew_turn_execution(h.session_id, old.lease_token, 0)
    await h.tasks.claim(old.id, worker_id="second-expiry", expected_binding=h.binding)
    lost = await h.tasks.get(old.id)
    next_task = await h.tasks.ensure_framework_message_recovery(old.id)
    assert next_task is not None
    # A newer unrelated snapshot must never replace the precise proven result.
    await PostgresSessionStore(h.settings).save_snapshot(h.session_id, SessionSnapshot(
        id="unrelated-snapshot", session_id=h.session_id, version=999, stage="completed",
        created_at=datetime.now(timezone.utc), graph_state={"turn_id": "different-turn", "final_response": "wrong"}))
    _, tasks, sessions, _ = build_services(h.settings, h.runtime, h.resources)
    claimed = await tasks.claim(next_task.id, worker_id="restarted", expected_binding=h.binding)
    await tasks.begin(claimed, resource_id="restarted", fencing_token=3)
    h.sessions = sessions
    response = await run(h, claimed)
    assert response.output.content == h.output_text
    assert response.output.id == (proof["output_message_id"] or proof["snapshot_id"])
    assert len((await h.store.get_session(h.session_id)).messages) == (1 if empty_output else 2)
    assert await tasks.get(original.id) == terminal and await tasks.get(old.id) == lost
    with pytest.raises(ContinuationLeaseLostError):
        await FrameworkMessageStages(tasks).projected(old.runtime_owner, response.output.id)
    await tasks.finish(claimed, status="completed", result_status=response.session.status.value)
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    await h.dispatcher.handle_v2(QueuedTask("duplicate", outbox(h, next_task.id)["payload"]), worker_id="duplicate")
    assert h.native_runs == 1 and len(h.runtime.calls) == 1


@pytest.mark.asyncio
async def test_cleanup_failure_after_commit_cannot_rewrite_the_original_result(projection, monkeypatch, caplog):
    from types import SimpleNamespace

    h = projection
    attempts = []

    async def unavailable_resources(session_id, reason):
        attempts.append((session_id, reason))
        raise ConnectionError("injected resource inventory connection loss")

    h.sessions._session_resource_service = SimpleNamespace(cleanup_session=unavailable_resources)
    original = await selected(h)
    response, failure = None, None
    try:
        response = await run(h, original)
    except ConnectionError as exc:
        failure = exc
    projected = await stage(h, original)
    assert "application_projection_commit" in projected.source_manifest
    saved = await h.store.get_session(h.session_id)
    assert saved.status.value == "completed"
    assert saved.metadata["control"]["control_state"] == "completed"
    events = await h.store.list_events(h.session_id)
    assert len([event for event in events if event.type == "turn.completed"]) == 1
    assert not [event for event in events if event.type == "turn.interrupted"]
    assert failure is None and response.session.status.value == "completed"
    assert projected.phase == "projected"
    assert h.native_runs == len(h.runtime.calls) == 1
    assert attempts == [(h.session_id, "session_completed")]
    record, = [item for item in caplog.records if item.getMessage() == "session_resource_cleanup_failed_after_commit"]
    assert record.error_type == "ConnectionError" and record.session_id == h.session_id
    failures = [event for event in events if event.type == "session.post_commit_effect_failed"]
    event, = failures
    assert event.payload["effect_kind"] == "resource_cleanup"
    assert event.payload["status"] == "unknown" and event.payload["error_type"] == "ConnectionError"
    assert event.payload["source_snapshot_id"] == response.session.last_snapshot.id
    await h.tasks.finish(original, status="completed", result_status="completed")
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    for delivery in ("duplicate-after-cleanup-error", "second-duplicate"):
        await h.dispatcher.handle_v2(QueuedTask(delivery, outbox(h, original.id)["payload"]), worker_id="no-replay")
    assert attempts == [(h.session_id, "session_completed")]
    assert (await h.tasks.get(original.id)).status == "completed"
    assert await stage(h, original) == projected
    assert len([event for event in await h.store.list_events(h.session_id)
        if event.type == "session.post_commit_effect_failed"]) == 1


@pytest.mark.asyncio
async def test_memory_failure_has_a_separate_unknown_effect_not_a_false_runtime_failure(projection, monkeypatch, caplog):
    h = projection
    attempts = []
    private = "fixture-private-memory-error"

    async def unavailable_memory(**kwargs):
        attempts.append(kwargs)
        raise TimeoutError(private)

    monkeypatch.setattr(h.sessions, "_persist_turn_memory", unavailable_memory)
    original = await selected(h)
    response = await run(h, original)
    saved = await stage(h, original)
    assert response.session.status.value == "completed" and saved.phase == "projected"
    assert "application_projection_commit" in saved.source_manifest
    events = await h.store.list_events(h.session_id)
    failure, = [event for event in events if event.type == "session.post_commit_effect_failed"]
    assert failure.payload["effect_kind"] == "turn_memory"
    assert failure.payload["status"] == "unknown" and failure.payload["error_type"] == "TimeoutError"
    assert failure.payload["source_snapshot_id"] == response.session.last_snapshot.id
    assert len(attempts) == 1 and h.native_runs == len(h.runtime.calls) == 1
    assert not [event for event in events if event.type == "turn.interrupted"]
    assert private not in caplog.text and private not in failure.model_dump_json()


@pytest.mark.asyncio
async def test_failure_before_application_commit_still_fails_and_does_not_run_optional_effects(projection, monkeypatch):
    h = projection
    failure = ConnectionError("injected original application transaction failure")
    effects = []

    async def fail_commit(*args, **kwargs):
        raise failure

    async def observe_effect(**kwargs):
        effects.append(kwargs)

    monkeypatch.setattr(h.store, "save_session_with_events", fail_commit)
    monkeypatch.setattr(h.sessions, "_persist_turn_memory", observe_effect)
    original = await selected(h)
    with pytest.raises(ConnectionError) as captured:
        await run(h, original)
    assert captured.value is failure
    saved = await stage(h, original)
    assert "application_projection_commit" not in saved.source_manifest and saved.phase != "projected"
    assert effects == []
    assert not [event for event in await h.store.list_events(h.session_id)
        if event.type == "session.post_commit_effect_failed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["effect", "failure_record"])
@pytest.mark.parametrize("failure_type", [asyncio.CancelledError, ContinuationLeaseLostError])
async def test_post_commit_effect_preserves_cancellation_and_ownership_signals(boundary, failure_type, caplog):
    from types import SimpleNamespace
    from src.application.sessions.session_service import SessionService

    failure = failure_type("fixture-private-control-signal")
    written = []

    async def effect():
        if boundary == "effect":
            raise failure
        raise RuntimeError("fixture-private-effect-failure")

    async def append(session_id, event, **kwargs):
        written.append(event)
        raise failure

    service = SessionService.__new__(SessionService)
    service._store = SimpleNamespace(append_event=append)
    with pytest.raises(failure_type) as captured:
        await service._run_post_commit_effect(session_id="session", turn_id="turn", source_snapshot_id="snapshot",
            effect_kind="resource_cleanup", operation=effect, fenced_write={})
    assert captured.value is failure
    assert len(written) == (boundary == "failure_record")
    assert "fixture-private" not in caplog.text


@pytest.mark.asyncio
async def test_failure_observation_is_stable_private_and_visible_when_its_write_fails(caplog):
    from types import SimpleNamespace
    from src.application.sessions.session_service import SessionService

    effects, writes = [], []

    async def effect():
        effects.append(True)
        raise TimeoutError("fixture-private-effect-failure")

    async def append(session_id, event, **kwargs):
        writes.append((session_id, event, kwargs))
        raise ConnectionError("fixture-private-store-error")

    service = SessionService.__new__(SessionService)
    service._store = SimpleNamespace(append_event=append)
    kwargs = dict(session_id="session", turn_id="turn", source_snapshot_id="snapshot",
        effect_kind="turn_memory", operation=effect, fenced_write={"turn_lease_token": "fixture-private-token"})
    await service._run_post_commit_effect(**kwargs)
    assert effects == [True] and len(writes) == 1
    session_id, event, fence = writes[0]
    assert session_id == "session" and fence == kwargs["fenced_write"]
    assert event.type == "session.post_commit_effect_failed" and event.payload["status"] == "unknown"
    assert event.payload["effect_kind"] == "turn_memory" and event.payload["error_type"] == "TimeoutError"
    assert event.payload["source_snapshot_id"] == "snapshot" and event.payload["turn_id"] == "turn"
    from uuid import NAMESPACE_URL, uuid5

    effect_id = str(uuid5(NAMESPACE_URL, "enterprise-ai-qa-agent:post-commit-effect:session:turn:snapshot:turn_memory"))
    assert event.payload["effect_id"] == effect_id
    assert event.id == str(uuid5(NAMESPACE_URL, f"enterprise-ai-qa-agent:post-commit-failure:{effect_id}"))
    assert [record.getMessage() for record in caplog.records] == [
        "turn_memory_persist_failed_after_commit", "post_commit_effect_failure_record_failed"]
    assert all(record.exc_info is None for record in caplog.records)
    assert "fixture-private" not in caplog.text and "fixture-private" not in event.model_dump_json()


@pytest.mark.asyncio
async def test_memory_intent_is_atomic_before_effect_and_grants_no_execution_receipt(projection, monkeypatch):
    h = projection
    observed = []

    async def observe_memory(**kwargs):
        observed.append((await stage(h, original), kwargs["session"].id))

    monkeypatch.setattr(h.sessions, "_persist_turn_memory", observe_memory)
    original = await selected(h)
    response = await run(h, original)
    assert response.session.status.value == "completed" and len(observed) == 1
    at_effect, session_id = observed[0]
    raw = at_effect.source_manifest["post_commit_memory_intent"]
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryIntent

    intent = FrameworkTurnMemoryIntent.model_validate(raw)
    assert intent.requested and intent.session_id == session_id
    assert intent.source_snapshot_id == at_effect.source_manifest["application_projection_commit"]["snapshot_id"]
    assert intent.runtime_result_asset_sha256 == at_effect.source_manifest["runtime_result_asset"]["asset_sha256"]
    assert not {"status", "memory_ids", "completed_at", "execution_authority"}.intersection(raw)
    manifest = {key: value for key, value in at_effect.source_manifest.items() if key != "application_projection_commit"}
    assert at_effect.source_manifest["application_projection_commit"]["source_sha256"] == approval_value_hash(manifest)
    assert "post_commit_memory_intent" not in response.model_dump_json()
    saved = await stage(h, original)
    from src.runtime.framework_message_stages import validate_message_stage

    for delta in ({"effect_id": "forged"}, {"requested": False}, {"source_snapshot_id": "other"},
        {"runtime_result_asset_sha256": "b" * 64}, {"schema_version": 2}, {"status": "completed"},
        {"scope": "execution_permission"}):
        manifest = {**saved.source_manifest, "post_commit_memory_intent": {**raw, **delta}}
        with pytest.raises((FrameworkMessageStageRecoveryRequired, ValidationError)):
            validate_message_stage(saved.model_copy(update={"source_manifest": manifest,
                "source_sha256": approval_value_hash(manifest)}).model_dump())
    manifest = {key: value for key, value in saved.source_manifest.items() if key != "post_commit_memory_intent"}
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="lost its original Memory intent"):
        validate_message_stage(saved.model_copy(update={"source_manifest": manifest,
            "source_sha256": approval_value_hash(manifest)}).model_dump())


@pytest.mark.asyncio
async def test_memory_plan_freezes_each_policy_request_with_stable_identities(projection):
    h = projection
    original = await selected(h)
    await run(h, original)
    saved = await stage(h, original)
    raw = saved.source_manifest["post_commit_memory_plan"]

    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryPlan, turn_memory_request_id

    asset = saved.source_manifest["runtime_result_asset"]
    result = asset["runtime_result"]
    expected = MemoryRuntimeService.build_turn_memory_requests(
        session_id=h.session_id,
        turn_id=h.binding.turn_id,
        trace_id=result["state"]["trace_id"],
        user_message=asset["user_message"],
        assistant_message=result["output_text"],
        tool_results=list(result["state"].get("tool_results", [])),
        context_bundle=dict(result["state"].get("context_bundle", {})),
    )
    plan = FrameworkTurnMemoryPlan.model_validate(raw)
    assert plan.schema_version == 2
    assert plan.binding_fingerprint == h.binding.fingerprint
    assert plan.runtime_result_asset_sha256 == saved.source_manifest["runtime_result_asset"]["asset_sha256"]
    assert plan.source_snapshot_id == saved.source_manifest["application_projection_commit"]["snapshot_id"]
    assert [item.ordinal for item in plan.requests] == list(range(len(expected)))
    assert [item.request for item in plan.requests] == expected
    assert [item.request_id for item in plan.requests] == [
        turn_memory_request_id(plan.effect_id, index) for index in range(len(expected))
    ]
    assert len({item.request_id for item in plan.requests}) == len(plan.requests)
    assert not {"turn_lease_token", "compaction_key", "compaction_owner_id"}.intersection(
        plan.model_dump_json()
    )
    assert not {"memory_ids", "completed_at", "execution_authority", "retry_authority"}.intersection(
        plan.model_dump_json()
    )
    from src.runtime.framework_message_stages import validate_message_stage

    for delta in (
        {"effect_id": "forged"},
        {"requested": False},
        {"requests": [{**raw["requests"][0], "request_id": "forged"}, *raw["requests"][1:]]},
        {"completed": True},
    ):
        with pytest.raises((FrameworkMessageStageRecoveryRequired, ValidationError)):
            validate_message_stage(saved.model_copy(update={
                "source_manifest": {**saved.source_manifest, "post_commit_memory_plan": {**raw, **delta}},
                "source_sha256": approval_value_hash({
                    **saved.source_manifest, "post_commit_memory_plan": {**raw, **delta}
                }),
            }).model_dump())
    manifest = {key: value for key, value in saved.source_manifest.items()
        if key != "post_commit_memory_plan"}
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="lost its frozen Memory plan"):
        validate_message_stage(saved.model_copy(update={"source_manifest": manifest,
            "source_sha256": approval_value_hash(manifest)}).model_dump())


@pytest.mark.asyncio
async def test_historical_v1_memory_plan_reads_without_rewriting_original_projection(projection, monkeypatch):
    from copy import deepcopy

    from src.runtime import framework_application_projection as commits
    from src.runtime.framework_message_stages import validate_message_stage
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryPlan

    h = projection
    build = commits.build_turn_memory_plan

    def historical_plan(asset, **_kwargs):
        # 62772358b wrote this exact policy and digest with plan schema v1.
        values = build(asset).model_dump(mode="json", exclude={"asset_sha256"})
        values["schema_version"] = 1
        return FrameworkTurnMemoryPlan.model_validate({
            **values, "asset_sha256": approval_value_hash(values),
        })

    original = await selected(h)
    with monkeypatch.context() as legacy:
        legacy.setattr(commits, "build_turn_memory_plan", historical_plan)
        await run(h, original)
        historical = await stage(h, original)
    original_bytes = historical.model_dump_json()

    assert historical.source_manifest["post_commit_memory_plan"]["schema_version"] == 1
    assert validate_message_stage(historical.model_dump()) == historical
    assert (await stage(h, original)).model_dump_json() == original_bytes
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {h.settings.database.postgres_session_table} WHERE id=%s", (h.session_id,))
        proof = commits.require_application_commit(cur, h.settings, cur.fetchone(), h.binding, historical)
    assert proof.model_dump(mode="json") == historical.source_manifest["application_projection_commit"]

    forged = deepcopy(historical.source_manifest)
    plan = forged["post_commit_memory_plan"]
    plan["requests"][0]["request"]["content"] = "changed historical request"
    plan["asset_sha256"] = approval_value_hash({key: value for key, value in plan.items() if key != "asset_sha256"})
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="Memory plan differs"):
        validate_message_stage(historical.model_copy(update={
            "source_manifest": forged, "source_sha256": approval_value_hash(forged),
        }).model_dump())

    from tests.test_framework_partial_projection_recovery import dispatch, expire
    from tests.test_framework_projected_settlement import forbid_pipeline

    snapshot = await h.store.get_latest_snapshot(h.session_id)
    budget = await h.calls.snapshot(h.binding)
    terminal = await expire(h, original)
    successor = await h.tasks.ensure_framework_message_recovery(original.id)
    assert successor is not None
    retained = await stage(h, successor)
    assert retained.recoveries[-1].resume_phase == "settling"
    assert retained.source_manifest == historical.source_manifest
    forbid_pipeline(h, monkeypatch)
    await dispatch(h, successor)
    await dispatch(h, successor)
    assert (await h.tasks.get(successor.id)).status == "completed"
    assert await h.tasks.get(original.id) == terminal
    assert await stage(h, successor) == retained
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.calls.snapshot(h.binding) == budget
    assert h.native_runs == len(h.runtime.calls) == 1


@pytest.mark.asyncio
async def test_memory_plan_rolls_back_with_the_real_application_transaction(projection, monkeypatch):
    from src.runtime import framework_application_projection as commits
    from src.runtime.framework_message_stages import message_stage_table

    h = projection
    failure = ConnectionError("injected memory plan transaction rollback")
    record = commits.record_application_commit
    observed = []

    def record_then_abort(cur, settings, session, events, write, *, projection_source=None):
        record(cur, settings, session, events, write, projection_source=projection_source)
        cur.execute(f"SELECT record FROM {message_stage_table(h.settings)} WHERE binding_id=%s", (h.binding.binding_id,))
        observed.append(cur.fetchone()["record"]["source_manifest"]["post_commit_memory_plan"])
        raise failure

    monkeypatch.setattr(commits, "record_application_commit", record_then_abort)
    original = await selected(h)
    with pytest.raises(ConnectionError) as captured:
        await run(h, original)
    assert captured.value is failure and len(observed) == 1
    saved = await stage(h, original)
    assert "application_projection_commit" not in saved.source_manifest
    assert "post_commit_memory_intent" not in saved.source_manifest
    assert "post_commit_memory_plan" not in saved.source_manifest
    assert (await h.store.get_session(h.session_id)).status.value != "completed"


@pytest.mark.asyncio
async def test_memory_plan_persists_each_row_receipt_and_resumes_missing_rows(projection, monkeypatch):
    """A derived row and its receipt share one PostgreSQL transaction."""
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryExecution

    h = projection
    h.settings.database.postgres_memory_table = h.prefix + "_turn_memory"
    h.memories = PostgresVectorMemoryStore(h.settings)
    await h.memories.initialize()
    h.sessions._memory_runtime_service = MemoryRuntimeService(h.memories)
    calls = []
    original_write = h.memories.write

    async def fail_after_first(request, **kwargs):
        calls.append(kwargs.get("framework_memory_execution").request_id)
        if len(calls) == 2:
            raise ConnectionError("injected turn memory row failure")
        try:
            return await original_write(request, **kwargs)
        except Exception as exc:
            calls.append(f"error:{type(exc).__name__}:{exc}")
            raise

    monkeypatch.setattr(h.memories, "write", fail_after_first)
    task = await selected(h)
    response = await run(h, task)
    saved = await stage(h, task)
    assert response.session.status.value == "completed", calls
    assert saved.schema_version == 30, calls
    raw = saved.source_manifest["post_commit_memory_execution"]
    execution = FrameworkTurnMemoryExecution.model_validate(raw)
    assert execution.state == "running" and len(execution.row_receipts) == 1
    assert "post_commit_memory_plan" in saved.source_manifest
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["n"] == 1

    monkeypatch.setattr(h.memories, "write", original_write)
    await h.sessions._persist_turn_memory(
        session=await h.store.get_session(h.session_id),
        turn_id=h.binding.turn_id,
        trace_id="test-trace",
        user_message="ignored recovery input",
        assistant_message="ignored recovery output",
        tool_results=[],
        context_bundle={},
        fenced_write={"turn_lease_token": task.lease_token},
        framework_owner=task.runtime_owner,
    )
    recovered = await stage(h, task)
    final_execution = FrameworkTurnMemoryExecution.model_validate(
        recovered.source_manifest["post_commit_memory_execution"])
    assert final_execution.state == "completed"
    assert len(final_execution.row_receipts) == len(recovered.source_manifest["post_commit_memory_plan"]["requests"])
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["n"] == len(final_execution.row_receipts)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")


@pytest.mark.asyncio
async def test_memory_row_receipt_rollback_preserves_unavailable_embedding_outcome(projection, monkeypatch):
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
    import src.runtime.framework_turn_memory_projection as receipts

    h = projection
    h.settings.database.postgres_memory_table = h.prefix + "_turn_memory_rollback"
    h.memories = PostgresVectorMemoryStore(h.settings)
    await h.memories.initialize()
    h.sessions._memory_runtime_service = MemoryRuntimeService(h.memories)
    original = receipts.record_memory_row_projection

    def fail_after_receipt(*args, **kwargs):
        original(*args, **kwargs)
        raise ConnectionError("injected row receipt rollback")

    monkeypatch.setattr(receipts, "record_memory_row_projection", fail_after_receipt)
    task = await selected(h)
    response = await run(h, task)
    assert response.session.status.value == "completed"
    saved = await stage(h, task)
    execution = saved.source_manifest["post_commit_memory_execution"]
    assert execution["schema_version"] == 2
    assert execution["state"] == "running"
    assert execution["row_receipts"] == []
    assert len(execution["embedding_receipts"]) == 1
    assert execution["embedding_receipts"][0]["status"] == "unavailable"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["n"] == 0
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")


@pytest.mark.asyncio
async def test_memory_row_drift_is_not_masked_by_a_committed_receipt(projection, monkeypatch):
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    h = projection
    h.settings.database.postgres_memory_table = h.prefix + "_turn_memory_drift"
    h.memories = PostgresVectorMemoryStore(h.settings)
    await h.memories.initialize()
    h.sessions._memory_runtime_service = MemoryRuntimeService(h.memories)
    task = await selected(h)
    await run(h, task)
    saved = await stage(h, task)
    first_id = saved.source_manifest["post_commit_memory_execution"]["row_receipts"][0]["memory_id"]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET content='drifted' WHERE id=%s",
            (first_id,))
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="execution rows"):
        await h.sessions._persist_turn_memory(
            session=await h.store.get_session(h.session_id),
            turn_id=h.binding.turn_id,
            trace_id="test-trace",
            user_message="ignored",
            assistant_message="ignored",
            tool_results=[],
            context_bundle={},
            fenced_write={"turn_lease_token": task.lease_token},
            framework_owner=task.runtime_owner,
        )
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")


@pytest.mark.asyncio
async def test_memory_request_id_collision_without_receipt_requires_reconciliation(projection, monkeypatch):
    """A legacy row with a deterministic request ID cannot impersonate a receipt."""
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore

    h = projection
    h.settings.database.postgres_memory_table = h.prefix + "_turn_memory_collision"
    h.memories = PostgresVectorMemoryStore(h.settings)
    await h.memories.initialize()
    h.sessions._memory_runtime_service = MemoryRuntimeService(h.memories)
    original_write = h.memories.write
    injected = False

    async def insert_legacy_collision(request, **kwargs):
        nonlocal injected
        execution = kwargs.get("framework_memory_execution")
        if execution is not None and not injected:
            injected = True
            legacy = request.model_copy(update={
                "turn_lease_token": None,
                "metadata": {**request.metadata, "memory_id": execution.request_id},
            })
            await original_write(legacy)
        return await original_write(request, **kwargs)

    monkeypatch.setattr(h.memories, "write", insert_legacy_collision)
    task = await selected(h)
    response = await run(h, task)
    assert response.session.status.value == "completed"
    failure_events = [event for event in await h.store.list_events(h.session_id)
        if event.type == "session.post_commit_effect_failed"]
    assert len(failure_events) == 1
    assert failure_events[0].payload["effect_kind"] == "turn_memory"
    assert failure_events[0].payload["status"] == "unknown"
    saved = await stage(h, task)
    execution = saved.source_manifest["post_commit_memory_execution"]
    assert execution["row_receipts"] == []
    assert len(execution["embedding_receipts"]) == 1
    assert execution["embedding_receipts"][0]["status"] == "unavailable"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_memory_table}")
        assert cur.fetchone()["n"] == 1
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")


@pytest.mark.asyncio
async def test_empty_result_records_memory_intent_without_a_copy_request(projection):
    h = projection
    h.output_text = ""
    original = await selected(h)
    response = await run(h, original)
    saved = await stage(h, original)
    intent = saved.source_manifest["post_commit_memory_intent"]
    plan = saved.source_manifest["post_commit_memory_plan"]
    assert response.session.status.value == "completed" and intent["requested"] is False
    assert intent["source_snapshot_id"] == saved.source_manifest["application_projection_commit"]["snapshot_id"]
    assert plan["requested"] is False and plan["requests"] == []


@pytest.mark.parametrize("delta", [{"schema_version": True}, {"schema_version": 1.0},
    {"derivation_contract_version": True}, {"derivation_contract_version": 1.0}, {"requested": 1}])
def test_memory_intent_requires_explicit_integer_versions_and_boolean_request(delta):
    from src.schemas.framework_projection_commit import FrameworkTurnMemoryIntent

    raw = {"schema_version": 1, "derivation_contract_version": 1, "effect_id": "memory-effect",
        "session_id": "session", "turn_id": "turn", "binding_fingerprint": "a" * 64,
        "runtime_result_asset_sha256": "b" * 64, "source_snapshot_id": "snapshot", "requested": True}
    with pytest.raises(ValidationError):
        FrameworkTurnMemoryIntent.model_validate({**raw, **delta})


@pytest.mark.asyncio
async def test_legacy_application_commit_without_memory_intent_remains_readable(projection, monkeypatch):
    from src.runtime.framework_message_stages import message_stage_table
    from src.runtime.framework_application_projection import load_committed_projection

    h = projection
    original = await selected(h)
    async def lose_ack(*args, **kwargs):
        raise ConnectionError("injected legacy application commit before stage ACK")

    # The A1 reader serves the committed-before-ACK window, not projected
    # settlement. Preserve its original execution-owner and phase contract.
    with monkeypatch.context() as patch:
        patch.setattr(FrameworkMessageStages, "projected", lose_ack)
        with pytest.raises(ConnectionError, match="legacy application commit before stage ACK"):
            await run(h, original)
    saved = await stage(h, original)
    assert saved.phase == "runtime_submitted"
    # Reconstruct the pre-v25 record shape in the isolated fixture only.
    legacy = legacy_application_commit_stage(saved, 24)
    manifest = legacy.source_manifest
    proof = manifest["application_projection_commit"]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE task_id=%s",
            (legacy.model_dump_json(), saved.task_id))
    read, snapshot, _ = await load_committed_projection(h.tasks, original.runtime_owner)
    assert read.snapshot_id == snapshot.id == proof["snapshot_id"]
    assert (await h.store.get_session(h.session_id)).status.value == "completed"
    await FrameworkMessageStages(h.tasks).projected(original.runtime_owner, read.output_message_id or read.snapshot_id)
    await h.tasks.finish(original, status="completed", result_status="completed")
    assert (await stage(h, original)).source_manifest == manifest


@pytest.mark.asyncio
async def test_memory_intent_rolls_back_with_the_real_application_transaction(projection, monkeypatch):
    from src.runtime import framework_application_projection as commits
    from src.runtime.framework_message_stages import message_stage_table

    h = projection
    failure = ConnectionError("injected application transaction rollback after intent recording")
    record = commits.record_application_commit
    observed = []

    def record_then_abort(cur, settings, session, events, write, *, projection_source=None):
        record(cur, settings, session, events, write, projection_source=projection_source)
        cur.execute(f"SELECT record FROM {message_stage_table(h.settings)} WHERE binding_id=%s", (h.binding.binding_id,))
        observed.append(cur.fetchone()["record"]["source_manifest"]["post_commit_memory_intent"])
        raise failure

    monkeypatch.setattr(commits, "record_application_commit", record_then_abort)
    original = await selected(h)
    with pytest.raises(ConnectionError) as captured:
        await run(h, original)
    assert captured.value is failure and len(observed) == 1
    saved = await stage(h, original)
    assert "application_projection_commit" not in saved.source_manifest
    assert "post_commit_memory_intent" not in saved.source_manifest
    assert (await h.store.get_session(h.session_id)).status.value != "completed"


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["after_commit", "before_post_commit_effect", "after_turn_memory_row"])
async def test_official_deep_agent_worker_killed_after_commit_recovers_without_second_http_request(admission, window):
    from tests.test_framework_graph_input_asset import assert_submitted_worker_stage
    from redis.asyncio import Redis
    from src.application.models.framework_model_call_policy import model_config_fingerprint
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.redis_task_worker import RedisTaskWorker
    from tests.test_framework_chat_models import _config, _provider
    from tests.test_runtime_binding_persistence import make_command
    from tests.test_framework_model_admission import submit
    from src.runtime.resource_lease_manager import ResourceLease

    h = admission
    if window == "after_turn_memory_row":
        from src.application.context.memory_runtime_service import MemoryRuntimeService
        from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore

        h.settings.database.postgres_memory_table = h.prefix + "_turn_memory_hard_kill"
        h.memories = PostgresVectorMemoryStore(h.settings)
        await h.memories.initialize()
        h.sessions._memory_runtime_service = MemoryRuntimeService(h.memories)
    # Importing the official graph can synchronously block the event loop on a
    # cold artifact. A 1s lease tests startup speed, not this commit boundary.
    # Keep a normal lease while executing; expire it only after the hard kill.
    h.settings.orchestration.resource_default_lease_seconds = 30
    waiting = Redis.from_url(h.settings.database.redis_url, decode_responses=True, socket_timeout=45)
    process = None
    try:
        with _provider("openai_chat_completions") as (url, requests):
            config = _config("openai_chat_completions", url)
            h.binding = h.binding.model_copy(update={"model_config_fingerprint": model_config_fingerprint(config)})
            h.command = make_command(h, h.binding)
            h.payload = h.payload.model_copy(update={"model_key": config.key, "mode_key": "code_review"})
            h.budget = h.budget.model_copy(update={"model_config_fingerprints": {config.key: h.binding.model_config_fingerprint}})
            original = await submit(h)
            queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
                group="projection-kill", client=h.redis)
            await queue.connect()
            assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
            gate = h.prefix + ":projection-committed"
            process = multiprocessing.get_context("spawn").Process(target=worker_waiting_after_application_commit,
                args=(h.settings.model_dump(mode="json"), config.model_dump(mode="json"), h.prefix, gate, window))
            process.start()
            assert await waiting.blpop(gate, timeout=40) is not None
            before = await h.store.get_session(h.session_id)
            saved = await stage(h, original)
            assert_submitted_worker_stage(saved)
            proof = saved.source_manifest["application_projection_commit"]
            if window == "before_post_commit_effect":
                intent = saved.source_manifest["post_commit_memory_intent"]
                assert intent["requested"] is True
                assert intent["runtime_result_asset_sha256"] == saved.source_manifest["runtime_result_asset"]["asset_sha256"]
                assert intent["source_snapshot_id"] == proof["snapshot_id"]
                assert intent["scope"] == "derived_turn_memory_intent_only"
            if window == "after_turn_memory_row":
                from src.schemas.framework_projection_commit import FrameworkTurnMemoryExecution

                execution = FrameworkTurnMemoryExecution.model_validate(
                    (await stage(h, original)).source_manifest["post_commit_memory_execution"])
                assert execution.state == "running" and len(execution.row_receipts) == 1
            assert before.status.value == "completed" and len(requests) == 1
            assert process.is_alive()
            process.terminate()
            await asyncio.to_thread(process.join, 10)
            assert not process.is_alive() and process.exitcode != 0
            active = await h.tasks.get(original.id)
            assert await h.store.renew_turn_execution(h.session_id, active.lease_token, 0)
            lease_data = next(item for item in await h.resources.list_active() if item["session_id"] == h.session_id)
            lease = ResourceLease(**{key: value for key, value in lease_data.items()
                if key in ResourceLease.__dataclass_fields__}, lease_expire_at=datetime.now(timezone.utc))
            assert await h.resources.renew(lease, lease_seconds=1)
            await asyncio.sleep(1.1)
            await h.resources.reap_expired()
            h.settings.orchestration.resource_default_lease_seconds = 300
            await h.tasks.claim(original.id, worker_id="expiry", expected_binding=h.binding)
            terminal = await h.tasks.get(original.id)
            successor = await h.tasks.ensure_framework_message_recovery(original.id)
            assert successor is not None
            h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
            assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1

            async def handle(item):
                await h.dispatcher.handle_v2(item, worker_id="projection-successor")

            worker = RedisTaskWorker(queue, consumer="projection-successor", handler=handle, block_ms=0)
            assert await worker.run_once() == 1
            assert (await h.tasks.get(successor.id)).status == "completed"
            assert await h.tasks.get(original.id) == terminal
            after = await h.store.get_session(h.session_id)
            assert after.status.value == "completed" and len(after.messages) == 2
            assert after.messages[-1].id == proof["output_message_id"]
            assert after.messages[-1].content == before.messages[-1].content
            assert len(requests) == 1 and h.runtime.calls == []
            assert len([e for e in await h.store.list_events(h.session_id) if e.type == "turn.completed"]) == 1
            if window == "after_turn_memory_row":
                assert len([e for e in await h.store.list_events(h.session_id)
                    if e.type == "memory.persisted"]) == 1
            if window == "before_post_commit_effect":
                assert (await stage(h, successor)).source_manifest["post_commit_memory_intent"] == intent
            if window == "after_turn_memory_row":
                final_stage = await stage(h, successor)
                final_execution = FrameworkTurnMemoryExecution.model_validate(
                    final_stage.source_manifest["post_commit_memory_execution"])
                assert final_execution.state == "completed"
                assert len(final_execution.row_receipts) == len(
                    final_stage.source_manifest["post_commit_memory_plan"]["requests"])
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_memory_table}")
                    # The frozen policy may contain multiple rows (for
                    # example user, assistant and long-term summaries).  A
                    # recovered run must have exactly one physical row per
                    # committed execution receipt, never a duplicate.
                    assert cur.fetchone()["n"] == len(final_execution.row_receipts)
                    cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        await waiting.aclose()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")
