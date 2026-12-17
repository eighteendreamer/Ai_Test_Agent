"""Resume the real ordinary wait through its original message recovery chain."""
import asyncio
from copy import deepcopy
import hashlib
import multiprocessing
import os
from types import SimpleNamespace

import pytest

from src.runtime.framework_message_pending_reader import (
    pending_recovery_sha256, pending_recovery_sha256_matches, read_pending_message,
)
from src.schemas.framework_approval import approval_value_hash
from src.infrastructure.postgres_runtime import postgres_connect
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)
from tests.test_framework_approval_recovery import outbox, run_delivery
from tests.test_framework_chat_models import TRANSPORTS


LIVE_RUSTFS = pytest.mark.skipif(os.getenv("QA_RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires existing RustFS and a fixture-owned object")


def _pending_digest_sample():
    def dumped(value):
        return SimpleNamespace(model_dump=lambda mode="json": value)

    binding = dumped({"binding_id": "binding", "turn_id": "turn"})
    source = SimpleNamespace(binding=binding, model_dump=lambda mode="json": {"task_id": "task"})
    return SimpleNamespace(source=source, graph_input_asset=SimpleNamespace(asset_sha256="g" * 64),
        native_read=SimpleNamespace(proof=dumped({"checkpoint_id": "checkpoint"})),
        checkpoint_event_prefix=dumped({"schema_version": 2, "events": []}),
        event_references=(dumped({"event_id": "event"}),), event_log=[{"type": "tool.execution_completed"}],
        model_calls_sha256="m" * 64, tool_jobs_sha256="j" * 64, tool_artifacts_sha256="a" * 64,
        tool_external_objects_sha256="x" * 64)


def test_pending_recovery_hash_versions_preserve_stage46_stage47_and_require_stage48_marker():
    read = _pending_digest_sample()
    original_material = {
        "scope": "settled_ordinary_graph_pending",
        "binding": read.source.binding.model_dump(mode="json"),
        "source": read.source.model_dump(mode="json"),
        "graph_input_sha256": read.graph_input_asset.asset_sha256,
        "native_pending": read.native_read.proof.model_dump(mode="json"),
        "checkpoint_event_prefix": read.checkpoint_event_prefix.model_dump(mode="json"),
        "event_references": [item.model_dump(mode="json") for item in read.event_references],
        "event_log_sha256": approval_value_hash(read.event_log),
        "model_calls_sha256": read.model_calls_sha256,
        "tool_jobs_sha256": read.tool_jobs_sha256,
    }
    legacy_hash = approval_value_hash({"schema_version": 1, **original_material})
    legacy_artifact_hash = approval_value_hash({"schema_version": 1, **original_material,
        "tool_artifacts_sha256": read.tool_artifacts_sha256})
    stage47_hash = approval_value_hash({"schema_version": 2, **original_material,
        "tool_artifacts_sha256": read.tool_artifacts_sha256})
    stage48_hash = approval_value_hash({"schema_version": 3, **original_material,
        "tool_artifacts_sha256": read.tool_artifacts_sha256,
        "tool_external_objects_sha256": read.tool_external_objects_sha256})
    assert pending_recovery_sha256(read, version=1) == legacy_hash
    assert pending_recovery_sha256(read, version=2) == stage47_hash
    assert pending_recovery_sha256(read, version=3) == stage48_hash
    for digest in (legacy_hash, legacy_artifact_hash):
        link = SimpleNamespace(pending_sha256=digest, pending_sha256_version=None)
        assert pending_recovery_sha256_matches(read, link, stage_schema_version=46)
        assert not pending_recovery_sha256_matches(read, link, stage_schema_version=47)

    link = SimpleNamespace(pending_sha256=stage47_hash, pending_sha256_version=2)
    assert pending_recovery_sha256_matches(read, link, stage_schema_version=47)
    assert not pending_recovery_sha256_matches(read, link, stage_schema_version=48)
    link = SimpleNamespace(pending_sha256=stage48_hash, pending_sha256_version=3)
    assert pending_recovery_sha256_matches(read, link, stage_schema_version=48)
    assert not pending_recovery_sha256_matches(read, link, stage_schema_version=47)


def test_legacy_recovery_link_does_not_acquire_a_null_event_inheritance_field():
    from datetime import datetime, timezone
    from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink

    link = FrameworkMessageRecoveryLink(task_id="successor", predecessor_task_id="original",
        predecessor_attempt_id="attempt", predecessor_owner_epoch=1, budget_sha256="a" * 64,
        admitted_at=datetime(2026, 12, 9, tzinfo=timezone.utc))
    assert "native_event_references" not in link.model_dump(mode="json")
    assert "pending_source" not in link.model_dump(mode="json")
    assert "pause_request_sha256" not in link.model_dump(mode="json")
    assert FrameworkMessageRecoveryLink.model_validate_json(link.model_dump_json()) == link


def test_paused_subagent_pending_has_a_distinct_recovery_digest_version():
    from dataclasses import replace
    from src.runtime.framework_message_pending_reader import (
        FrameworkPausedSubagentOriginalRead, pending_recovery_digest_version,
        pending_recovery_sha256, pending_recovery_sha256_matches,
    )

    sample = _pending_digest_sample()
    source = sample.source
    native_proof = {"checkpoint_id": "root", "next_nodes": ["tools"]}
    event_reference = SimpleNamespace(model_dump=lambda mode="json": {"event_id": "paused"})
    read = FrameworkPausedSubagentOriginalRead(root_native_read=SimpleNamespace(
        proof=SimpleNamespace(model_dump=lambda mode="json": native_proof)),
        child_pending=SimpleNamespace(checkpoint_id="child", checkpoint_sha256="c" * 64,
            snapshot_sha256="s" * 64, pending_writes_sha256="w" * 64),
        checkpoint_event_prefix=SimpleNamespace(model_dump=lambda mode="json": {"prefix": "original"}),
        event_log=({"type": "graph.subagent_paused"},), event_references=(event_reference,),
        subagent_events=({"type": "paused"},), original_sha256="a" * 64,
        source=source)

    expected_hash = approval_value_hash({
        "scope": "paused_subagent_checkpoint_callback_original",
        "binding": source.binding.model_dump(mode="json"),
        "source": source.model_dump(mode="json"),
        "root_pending": native_proof,
        "child_checkpoint_id": "child", "child_checkpoint_sha256": "c" * 64,
        "child_snapshot_sha256": "s" * 64, "child_pending_writes_sha256": "w" * 64,
        "checkpoint_event_prefix": {"prefix": "original"},
        "event_references": [{"event_id": "paused"}],
        "event_log_sha256": approval_value_hash(list(read.event_log)),
        "subagent_events": [{"type": "paused"}],
    })
    read = replace(read, original_sha256=expected_hash)
    assert pending_recovery_digest_version(read) == 8
    assert pending_recovery_sha256(read, version=8) == expected_hash
    link = SimpleNamespace(pending_sha256_version=8, pending_sha256=expected_hash,
        pending_source=source, native_pending_proof=native_proof,
        native_event_references=[{"event_id": "paused"}])
    assert pending_recovery_sha256_matches(read, link, stage_schema_version=61)
    assert not pending_recovery_sha256_matches(read, link, stage_schema_version=60)
    assert not pending_recovery_sha256_matches(read,
        SimpleNamespace(**{**vars(link), "native_event_references": []}), stage_schema_version=61)
    assert not pending_recovery_sha256_matches(read,
        SimpleNamespace(**{**vars(link), "native_pending_proof": {"checkpoint_id": "foreign"}}),
        stage_schema_version=61)
    assert not pending_recovery_sha256_matches(
        replace(read, original_sha256="a" * 64), link, stage_schema_version=61)
    with pytest.raises(ValueError, match="Paused subagent"):
        pending_recovery_sha256(_pending_digest_sample(), version=8)


def test_message_recovery_link_accepts_the_reserved_paused_child_digest_version():
    from datetime import datetime, timezone
    from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink

    link = FrameworkMessageRecoveryLink(task_id="successor", predecessor_task_id="original",
        predecessor_attempt_id="attempt", predecessor_owner_epoch=1, budget_sha256="budget",
        admitted_at=datetime(2026, 12, 10, tzinfo=timezone.utc), resume_phase="native_continuing",
        source_sha256="a" * 64, execution_sha256="b" * 64, model_calls_sha256="c" * 64,
        pending_sha256="d" * 64, pending_sha256_version=8,
        native_pending_proof={"checkpoint_id": "root"})
    assert link.pending_sha256_version == 8


@pytest.mark.asyncio
async def test_paused_subagent_original_is_not_sealed_by_ordinary_recovery(monkeypatch):
    from src.runtime.framework_message_pending_reader import FrameworkPausedSubagentOriginalRead
    from src.runtime.framework_message_recovery import FrameworkMessageRecovery
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_runtime_binding_persistence import make_binding

    binding = make_binding("paused-session", "paused-turn")
    source = RuntimeCheckpointSource(binding=binding, owner_epoch=1, task_id="paused-message",
        attempt_id="paused-attempt", worker_id="paused-worker")
    paused = FrameworkPausedSubagentOriginalRead(
        root_native_read=None, child_pending=None, checkpoint_event_prefix=None,
        event_log=(), event_references=(), subagent_events=(), original_sha256="a" * 64)
    calls = []

    def ensure_call(task_id, *, inspect_original=False, original=None, existing_only=False):
        calls.append((task_id, inspect_original, original, existing_only))
        if inspect_original:
            return source
        return SimpleNamespace(id="unsafe-successor", runtime_binding=binding)

    async def read_paused(*_args, **_kwargs):
        return paused

    recovery = FrameworkMessageRecovery(SimpleNamespace(_settings=object()))
    recovery._ensure = ensure_call
    monkeypatch.setattr("src.runtime.framework_message_pending_reader.read_pending_message", read_paused)

    admitted = await recovery.ensure(source.task_id, native_reader=object())

    assert admitted is None
    assert len(calls) == 1 and calls[0][1] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["pause_before_expiry"], indirect=True)
@pytest.mark.parametrize("second_loss", [False, True])
async def test_native_recovery_keeps_pause_until_explicit_resume(ordinary_pending_message, caplog, second_loss, monkeypatch):
    from src.schemas.agent_task import AgentTaskCommandV2
    from src.schemas.session import ResumeSessionRequest

    h = ordinary_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    original = await h.tasks.get(h.owner.id)
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    assert successor is not None, [(getattr(item, "recovery_reason", None), getattr(item, "reason", None))
        for item in caplog.records if item.getMessage() == "framework_message_recovery_not_admitted"]
    assert await h.tasks.pause_request(successor.id) == (True, "hold after tool settlement")
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    assert stage.schema_version == 62
    audit, = [event for event in await h.store.list_events(h.session_id) if event.type == "runtime.pause_requested"]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT payload FROM {h.settings.database.postgres_event_table} WHERE id=%s", (audit.id,))
        raw = cur.fetchone()["payload"]
    assert raw["_harness_context"]["attempt_id"] == h.owner.attempt_id
    assert stage.recoveries[-1].pause_request_sha256 == approval_value_hash(raw)
    if second_loss:
        from tests.test_framework_approval_recovery import expire

        claimed = await h.tasks.claim(successor.id, worker_id="pause-before-adoption", expected_binding=h.binding)
        await h.tasks.begin(claimed, resource_id="pause-before-adoption", fencing_token=4)
        lost = await expire(h, claimed)
        successor = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
        assert successor is not None and successor.parent_task_id == lost.id
        assert await h.tasks.pause_request(successor.id) == (True, "hold after tool settlement")

    async def disallow_reassembly(*args, **kwargs):
        pytest.fail("Native recovery must retain the frozen preparation")

    monkeypatch.setattr(h.runtime, "_prepare_new_deep_agent_state", disallow_reassembly)
    await run_delivery(h, successor.id)
    parked = await h.tasks.get(successor.id)
    assert (parked.status, parked.result_status) == ("paused", "paused"), parked.error_code
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.stage == "paused"
    pause = snapshot.graph_state["pending_turn"]["native_pause"]
    assert pause["reason"] == "hold after tool settlement" and pause["boundary"] == "before_model"
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
    await run_delivery(h, successor.id)
    assert (await h.store.get_latest_snapshot(h.session_id)) == snapshot and len(h.pending_requests) == 1
    binding, parent = await h.tasks.get_framework_pause_resume_context(h.session_id, snapshot.id)
    assert binding == h.binding and parent.id == successor.id
    if second_loss:
        assert await h.tasks.get(lost.id) == lost
    command = AgentTaskCommandV2(task_id="resume-after-loss", operation="manual_resume", session_id=h.session_id,
        turn_id=binding.turn_id, request_id="explicit-continue", trace_id=parent.trace_id,
        runtime_binding=binding, parent_task_id=parent.id, reference_id=snapshot.id, project_id=parent.project_id)
    resumed = await h.tasks.submit_resume(command, ResumeSessionRequest(reason="continue after loss",
        client_request_id=command.request_id), idempotency_key=command.request_id)
    await run_delivery(h, resumed.id)
    finished = await h.tasks.get(resumed.id)
    assert (finished.status, finished.result_status) == ("completed", "completed"), finished.error_code
    assert (await h.store.get_latest_snapshot(h.session_id)).stage == "completed"
    saved = h.pending_stages.get(h.owner.id, h.session_id, include_continuations=True)
    assert saved.phase == "projected" and saved.pause_resumes[-1].predecessor_task_id == successor.id
    assert saved.source_manifest["runtime_result_asset"]["task_id"] == resumed.id
    assert all(link.pause_request_sha256 == approval_value_hash(raw) for link in saved.recoveries)
    await run_delivery(h, resumed.id)
    assert len(h.pending_requests) == 2 and h.effects == h.pending_original_effects
    assert await h.tasks.get(h.owner.id) == original and await h.tasks.get(successor.id) == parked
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["pause_before_expiry"], indirect=True)
@pytest.mark.parametrize("changed", ["message", "audit", "successor"])
async def test_inherited_pause_rejects_drift_before_execution(ordinary_pending_message, changed):
    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    assert successor is not None
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if changed == "message":
            cur.execute(f"UPDATE {h.settings.database.postgres_message_table} SET content=%s WHERE id=%s",
                ("changed after pause", h.owner.user_message_id))
        elif changed == "audit":
            cur.execute(f"UPDATE {h.settings.database.postgres_event_table} "
                "SET payload=payload-'runtime_source_transition' WHERE session_id=%s AND type='runtime.pause_requested'",
                (h.session_id,))
        else:
            cur.execute(f"UPDATE {h.tasks._tasks} SET pause_requested=FALSE WHERE id=%s", (successor.id,))
        assert cur.rowcount == 1
    denied = await h.tasks.claim(successor.id, worker_id="changed-proof", expected_binding=h.binding)
    assert denied.status == "recovery_required" and denied.attempt_no == 0
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_settled_ordinary_wait_recovers_original_graph_and_all_application_material(ordinary_pending_message, caplog):
    h = ordinary_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    original_task = await h.tasks.get(h.owner.id)
    original_jobs = deepcopy(h.pending_original_jobs)
    before_events = await h.store.list_events(h.session_id)
    candidate = await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=adapter.open_native_reader)
    tool_events = [event for event in before_events if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]
    assert len(tool_events) == 1 and tool_events[0].payload["tool_job_id"] == candidate.tool_materials[0].record.job_id
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=adapter.open_native_reader)
    if successor is None:
        rejection = next((record for record in reversed(caplog.records)
            if record.getMessage() == "framework_message_recovery_not_admitted"), None)
        assert successor is not None, ("Settled ordinary checkpoint still has no admitted native continuation; "
            f"recovery_reason={getattr(rejection, 'recovery_reason', None)!r}; "
            f"reason={getattr(rejection, 'reason', None)!r}")
    assert successor.operation == "message_recover" and successor.parent_task_id == h.owner.id
    assert await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=adapter.open_native_reader) == successor
    assert await h.tasks.get(h.owner.id) == original_task
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    await run_delivery(h, successor.id)
    completed = await h.tasks.get(successor.id)
    assert completed.status == "completed" and completed.result_status == "completed"
    assert await h.tasks.get(h.owner.id) == original_task
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == original_jobs
    assert h.effects == h.pending_original_effects and len(h.pending_requests) == 2
    budget = await h.calls.snapshot(h.binding)
    assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.stage == "completed"
    assert {record["input"]["value"] for record in snapshot.graph_state["tool_results"]} == {"A", "B"}
    assert len(snapshot.graph_state["tool_messages"]) == 2
    events = await h.store.list_events(h.session_id)
    assert next(event for event in events if event.id == tool_events[0].id) == tool_events[0]
    assert len([event for event in events if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]) == 2
    assert len([event for event in events if event.type == "runtime.turn_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]) == 1
    before_replay = (deepcopy(events), deepcopy(snapshot), len(h.pending_requests))
    await run_delivery(h, successor.id)
    assert (await h.store.list_events(h.session_id), await h.store.get_latest_snapshot(h.session_id), len(h.pending_requests)) == before_replay


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("old_revision,old_stage,ordinary_pending_message", [
    ("7cb233c994ed869fef0adfe23447fd2d79455e51", 49, "archived_reader"),
    ("24435b225", 50, "archived_reader"),
    ("27f45cf3c82b3c3151f34c0177211ebba716c4d1", 61, "archived_pause"),
], indirect=["ordinary_pending_message"])
async def test_settled_ordinary_wait_recovers_in_a_fresh_worker(
    ordinary_pending_message, root_budget_provider, tmp_path, old_revision, old_stage,
):
    from pathlib import Path

    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_release_archive import archive_release, restore_release
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_model_reader_admission import database_state
    from tests.test_framework_release_workers import run_worker

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    original_task = await h.tasks.get(h.owner.id)
    original_jobs = deepcopy(h.pending_original_jobs)
    original_events = await h.store.list_events(h.session_id)
    original_starts = [event for event in original_events if event.type == "runtime.turn_started"
        and event.payload.get("turn_id") == h.binding.turn_id]
    assert len(original_starts) == 1
    original_tools = [event for event in original_events if event.type == "tool.execution_completed"
        and event.payload.get("turn_id") == h.binding.turn_id]
    assert len(original_tools) == 1

    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:ordinary-recovery:v2"
    queue = RedisTaskQueue(
        h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2",
        client=h.redis,
    )
    await queue.connect()
    processes = []
    try:
        successor = await h.tasks.ensure_framework_message_recovery(
            h.owner.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader,
        )
        assert successor is not None and successor.operation == "message_recover"
        assert await h.outbox.relay_once(queue) == 1
        stage = h.pending_stages.get(h.owner.id, h.session_id)
        assert stage.schema_version == (62 if old_stage == 61 else 51)
        checkout = Path(__file__).resolve().parents[2]
        release_store = tmp_path / f"stage{old_stage}-release"
        reference = await asyncio.to_thread(archive_release, checkout, release_store,
            revision=old_revision)
        source = tmp_path / f"stage{old_stage}-source"
        manifest = restore_release(release_store, reference, source)
        capabilities = manifest.environment["worker_capabilities"]
        assert capabilities["message_stage_max_version"] == old_stage
        assert capabilities["dependency_lock_sha256"] == h.binding.dependency_lock_sha256
        before = database_state(h)
        entries = await h.redis.xrange(queue.stream)
        h.settings.deep_agents.enabled = True
        h.settings.deep_agents.checkpoint_enabled = True
        old = await run_worker(h, (release_store, {"old": (source, reference, manifest)}), "old",
            consumer=f"stage{old_stage}-reader", group=queue.group)
        assert old["processed"] == old["executions"] == 0 and old["seen"] == 1
        assert old["reasons"] == ["framework_message_stage_unavailable"]
        assert old["retry_count"] == 0 and old["message_id"] == entries[0][0]
        pending, = await queue.pending()
        assert pending["message_id"] == old["message_id"] and pending["consumer"] == f"stage{old_stage}-reader"
        assert database_state(h) == before
        assert await h.redis.xrange(queue.stream) == entries
        assert len(requests) == 1 and h.effects == h.pending_original_effects

        ctx = multiprocessing.get_context("spawn")
        def start_worker(recovery_mode=None):
            worker = ctx.Process(
                target=framework_worker_process,
                args=(h.settings, h.prefix, h.binding, "none", recovery_mode, "inspect_value", True, transport, url),
            )
            processes.append(worker)
            worker.start()
            return worker

        async def join_worker(worker):
            await asyncio.to_thread(worker.join, 90)
            if worker.exitcode is None:
                pytest.fail(f"Fresh ordinary recovery Worker exceeded 90 seconds: pid={worker.pid}, alive={worker.is_alive()}")
            assert worker.exitcode == 0

        await join_worker(start_worker("execution-drain"))
        completed = await h.tasks.get(successor.id)
        if old_stage == 61:
            from src.schemas.agent_task import AgentTaskCommandV2
            from src.schemas.session import ResumeSessionRequest

            assert (completed.status, completed.result_status) == ("paused", "paused"), completed.error_code
            assert completed.attempt_no == 1 and not await queue.pending()
            assert await h.redis.xrange(queue.stream) == entries
            assert len(requests) == 1 and await h.redis.get(f"{h.prefix}:framework-effects") is None
            assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
            parked = completed
            paused_snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert paused_snapshot.stage == "paused"
            binding, parent = await h.tasks.get_framework_pause_resume_context(h.session_id, paused_snapshot.id)
            assert parent.id == parked.id and binding == h.binding
            command = AgentTaskCommandV2(task_id="cold-resume", operation="manual_resume", session_id=h.session_id,
                turn_id=binding.turn_id, request_id="continue-cold", trace_id=parent.trace_id,
                runtime_binding=binding, parent_task_id=parent.id, reference_id=paused_snapshot.id,
                project_id=parent.project_id)
            resumed = await h.tasks.submit_resume(command, ResumeSessionRequest(reason="explicit continue",
                client_request_id=command.request_id), idempotency_key=command.request_id)
            assert await h.outbox.relay_once(queue) == 1
            entries = await h.redis.xrange(queue.stream)
            assert len(entries) == 2
            await join_worker(start_worker())
            assert await h.tasks.get(parked.id) == parked
            completed = await h.tasks.get(resumed.id)
            assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == "2"
        assert completed.status == "completed" and completed.result_status == "completed"
        assert completed.attempt_no == 1
        assert not await queue.pending()
        assert await h.redis.xrange(queue.stream) == entries
        assert await h.redis.xlen(queue.stream + ":dead_letter") == 0

        # A duplicate stream delivery must only ACK the durable terminal task.
        await queue.enqueue(outbox(h, completed.id)["payload"])
        await join_worker(start_worker())
        assert await h.tasks.get(completed.id) == completed

        assert await h.tasks.get(h.owner.id) == original_task
        assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == original_jobs
        assert h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert len(requests) == 2
        budget = await h.calls.snapshot(h.binding)
        assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "completed"
        assert {record["input"]["value"] for record in snapshot.graph_state["tool_results"]} == {"A", "B"}
        assert len(snapshot.graph_state["tool_messages"]) == 2
        events = await h.store.list_events(h.session_id)
        assert [event for event in events if event.type == "runtime.turn_started"
            and event.payload.get("turn_id") == h.binding.turn_id] == original_starts
        assert next(event for event in events if event.id == original_tools[0].id) == original_tools[0]
        assert len([event for event in events if event.type == "tool.execution_completed"
            and event.payload.get("turn_id") == h.binding.turn_id]) == 2
        assert len([event for event in events if event.type == "runtime.turn_completed"
            and event.payload.get("turn_id") == h.binding.turn_id]) == 1
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_concurrent_duplicate_ordinary_recovery_claim_is_deferred_then_acked(ordinary_pending_message, root_budget_provider):
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    original_task = await h.tasks.get(h.owner.id)
    original_jobs = deepcopy(h.pending_original_jobs)
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:ordinary-recovery-race:v2"
    queue = RedisTaskQueue(
        h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2",
        client=h.redis,
    )
    await queue.connect()
    processes = []

    def start_worker(worker_id, *, pause_at="none", recovery_mode=None):
        worker = multiprocessing.get_context("spawn").Process(
            target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, pause_at, recovery_mode,
                "inspect_value", True, transport, url, worker_id),
        )
        processes.append(worker)
        worker.start()
        return worker

    async def join_worker(worker, timeout=90):
        await asyncio.to_thread(worker.join, timeout)
        if worker.exitcode is None:
            pytest.fail(f"Competing recovery Worker exceeded {timeout} seconds: pid={worker.pid}, alive={worker.is_alive()}")
        assert worker.exitcode == 0

    first = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(
            h.owner.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader,
        )
        assert successor is not None and successor.operation == "message_recover"
        assert await h.outbox.relay_once(queue) == 1

        first = start_worker("ordinary-recovery-owner", pause_at="before_message_execution")
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=first)
        first_claim = await h.tasks.get(successor.id)
        assert first_claim.status == "running" and first_claim.attempt_no == 1
        assert len(requests) == 1

        # Duplicate delivery arrives while the first Worker owns the live attempt.
        await queue.enqueue(outbox(h, successor.id)["payload"])
        contender = start_worker("ordinary-recovery-contender", recovery_mode="duplicate")
        await join_worker(contender)
        assert await h.redis.get(f"{h.prefix}:worker-processed:ordinary-recovery-contender") == "0"
        assert await h.tasks.get(successor.id) == first_claim
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 2
        assert len(requests) == 1
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None

        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        await join_worker(first)
        completed = await h.tasks.get(successor.id)
        assert completed.status == "completed" and completed.result_status == "completed"
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 1

        # A cold third Worker reclaims and ACKs the contender's deferred delivery.
        cleanup = start_worker("ordinary-recovery-duplicate-ack", recovery_mode="drain")
        await join_worker(cleanup)
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
        assert await h.tasks.get(successor.id) == completed
        assert await h.tasks.get(h.owner.id) == original_task
        assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == original_jobs
        assert h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert len(requests) == 2
        budget = await h.calls.snapshot(h.binding)
        assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "completed"
        assert {record["input"]["value"] for record in snapshot.graph_state["tool_results"]} == {"A", "B"}
        assert len(snapshot.graph_state["tool_messages"]) == 2
    finally:
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        for process in processes:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_native_pending_successor_lost_before_adoption_keeps_original_checkpoint_source(ordinary_pending_message):
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    claimed = await h.tasks.claim(successor.id, worker_id="preadoption-loss", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="preadoption-loss", fencing_token=4)
    lost = await expire(h, claimed)
    replacement = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
    assert replacement is not None and replacement.parent_task_id == lost.id
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    assert stage.schema_version == 51 and len(stage.recoveries) == 2
    assert stage.recoveries[0].native_pending_proof == stage.recoveries[1].native_pending_proof
    assert stage.recoveries[0].pending_sha256 == stage.recoveries[1].pending_sha256
    await run_delivery(h, replacement.id)
    assert (await h.tasks.get(replacement.id)).status == "completed"
    assert await h.tasks.get(lost.id) == lost
    assert len(h.pending_requests) == 2 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_reclaimed_lost_delivery_and_new_native_successor_share_one_worker_pass(
    ordinary_pending_message, root_budget_provider,
):
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:native-reclaim:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    await queue.connect()
    process = None
    try:
        reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
        assert await h.outbox.relay_once(queue) == 1
        deliveries = await queue.consume(consumer="lost-consumer", count=1, block_ms=1)
        assert len(deliveries) == 1
        claimed = await h.tasks.claim(successor.id, worker_id="lost-consumer", expected_binding=h.binding)
        await h.tasks.begin(claimed, resource_id="lost-consumer", fencing_token=4)
        lost = await expire(h, claimed)
        replacement = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
        assert replacement is not None and await h.outbox.relay_once(queue) == 1
        process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none", "execution-drain",
                "inspect_value", True, transport, url, "reclaim-and-continue"))
        process.start()
        await asyncio.to_thread(process.join, 90)
        assert process.exitcode == 0
        assert await h.redis.get(f"{h.prefix}:worker-processed:reclaim-and-continue") == "2"
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
        assert (await h.tasks.get(replacement.id)).status == "completed"
        assert await h.tasks.get(lost.id) == lost
        assert len(requests) == 2 and h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
    finally:
        if process is not None:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("changed", [None, "reference", "source", "admission", "claim", "ancestor", "proof", "stage", "boundary"])
async def test_adopted_successor_checkpoints_the_exact_inherited_prefix_before_new_graph_events(ordinary_pending_message, changed):
    from dataclasses import replace
    import json
    from langgraph.checkpoint.base import empty_checkpoint
    from src.application.deep_agents.native_pending import collect_native_pending
    from src.runtime.execution_context import framework_owner_scope, graph_event_scope
    from src.runtime.framework_event_completion import CHECKPOINT_PREFIX_KEY, read_checkpoint_event_prefix
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table
    from src.runtime.session_event_sink import SessionEventSink
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from src.schemas.session import ExecutionEvent

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    original = await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=reader)
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    claimed = await h.tasks.claim(successor.id, worker_id="prefix-adopter", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="prefix-adopter", fencing_token=4)
    await h.pending_stages.resume_native_continuing(claimed.runtime_owner, modes=h.sessions._mode_registry.list())
    sink = SessionEventSink(h.store, h.session_id, capacity=1, fence={}, runtime_owner=claimed.runtime_owner)
    for event in original.event_log:
        await sink.persist(ExecutionEvent(session_id=h.session_id, **event))
    sink.bind_checkpoint_preparation(original.graph_input_asset, model_budget_source="ledger")
    sink.bind_root_model_budget_material(original.checkpoint_event_prefix.root_model_budget_material)
    before_events = await h.store.list_events(h.session_id)
    before_budget = await h.calls.snapshot(h.binding)
    with framework_owner_scope(claimed.runtime_owner), graph_event_scope(sink):
        async with h.provider.open(owner=claimed.runtime_owner) as saver:
            previous = await saver.aget_tuple(original.native_read.snapshot.config)
            next_checkpoint = deepcopy(previous.checkpoint)
            fresh = empty_checkpoint()
            next_checkpoint.update(id=fresh["id"], ts=fresh["ts"])
            saved = await saver.aput(previous.config, next_checkpoint, previous.metadata, {})
            checked = await saver.aget_tuple(saved)
            prefix = checked.metadata[CHECKPOINT_PREFIX_KEY]
            assert prefix["schema_version"] == 3
            assert prefix["task_id"] == claimed.id
            assert prefix["events"] == [item.model_dump(mode="json") for item in original.event_references]
            assert prefix["inherited_prefix"]["prefix_sha256"] == original.checkpoint_event_prefix.prefix_sha256
            assert await saver.aget_tuple(previous.config) == previous
    assert await h.store.list_events(h.session_id) == before_events
    assert await h.calls.snapshot(h.binding) == before_budget
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    assert stage.schema_version == 51
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True,
            message_stage_max_version=50).require_message_stage_format(stage.model_dump(mode="json"))
    source = RuntimeCheckpointSource.model_validate(claimed.runtime_owner.model_dump(exclude={"owner_token"}))
    async with h.runtime._deep_agent_bound_runtime_adapter.open_native_reader(
        original.graph_input_asset, source=source) as (graph, saver):
        native = await collect_native_pending(graph, saver, saved)
    def read(selected):
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            return read_checkpoint_event_prefix(cur, h.settings, source, original.graph_input_asset, selected)
    assert read(native) == original.event_log
    receipt = deepcopy(native.checkpoint_event_prefix)
    if changed in {"reference", "source", "boundary"}:
        if changed == "reference":
            receipt["inherited_prefix"]["prefix_sha256"] = "f" * 64
        elif changed == "source":
            receipt["inherited_prefix"]["source"]["attempt_id"] = "foreign-original"
        else:
            receipt["events"][-1]["row_sha256"] = "f" * 64
        receipt["prefix_sha256"] = approval_value_hash({key: value for key, value in receipt.items() if key != "prefix_sha256"})
        native = replace(native, checkpoint_event_prefix=receipt)
    elif changed is not None:
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            if changed == "admission":
                cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=jsonb_set("
                    "payload,'{native_event_references_sha256}',%s::jsonb) WHERE session_id=%s "
                    "AND type='framework.message_recover_queued' AND payload->>'task_id'=%s",
                    (json.dumps("f" * 64), h.session_id, claimed.id))
            elif changed == "claim":
                cur.execute(f"DELETE FROM {h.settings.database.postgres_event_table} WHERE session_id=%s "
                    "AND type='agent_task.claimed' AND payload->>'task_id'=%s", (h.session_id, h.owner.id))
            elif changed == "ancestor":
                cur.execute(f"DELETE FROM {h.settings.deep_agents.checkpoint_schema}.checkpoints "
                    "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s",
                    (h.binding.thread_id, h.binding.checkpoint_namespace, previous.checkpoint["id"]))
            else:
                raw = stage.model_dump(mode="json")
                if changed == "proof":
                    raw["recoveries"][-1]["native_pending_proof"]["checkpoint_sha256"] = "f" * 64
                else:
                    raw["schema_version"] = 50
                cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                    (json.dumps(raw), h.binding.binding_id))
            assert cur.rowcount == 1
    if changed is not None:
        after_mutation = await h.store.list_events(h.session_id)
        with pytest.raises((FrameworkMessageStageRecoveryRequired, ValueError)):
            read(native)
        assert await h.store.list_events(h.session_id) == after_mutation
    if changed == "claim":
        from src.runtime.postgres_framework_model_calls import FrameworkModelRecoveryRequired

        with pytest.raises(FrameworkModelRecoveryRequired, match="owner_claim_missing"):
            await h.calls.snapshot(h.binding)
    else:
        assert await h.calls.snapshot(h.binding) == before_budget
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        cur.execute(f"SELECT record FROM {h.calls.calls_table} WHERE binding_id=%s", (h.binding.binding_id,))
        assert {row["record"]["intent"]["attempt_id"]: row["record"] for row in cur.fetchall()} == {
            call.intent.attempt_id: call.model_dump(mode="json") for call in before_budget.calls}
    async with h.provider.open(source=source) as saver:
        assert await saver.aget_tuple(saved) == checked


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_native_adoption_rechecks_lease_after_locked_original_read(ordinary_pending_message, monkeypatch):
    from src.runtime import framework_message_recovery as recovery
    from src.runtime.store import ContinuationLeaseLostError

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    claimed = await h.tasks.claim(successor.id, worker_id="delayed-adopter", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="delayed-adopter", fencing_token=4)
    before = h.pending_stages.get(h.owner.id, h.session_id)
    budget = await h.calls.snapshot(h.binding)
    events = await h.store.list_events(h.session_id)
    original = recovery.require_message_recovery_claim
    checked = []

    def delay_after_verification(cur, *args, **kwargs):
        result = original(cur, *args, **kwargs)
        # §1355: the heartbeat waited behind this transaction for 2.026 s.
        # Let the real DB clock pass the original expiry while still holding the lock.
        cur.execute(f"SELECT EXTRACT(EPOCH FROM (metadata->>'turn_lease_expires_at')::timestamptz "
            f"- clock_timestamp()) AS remaining FROM {h.settings.database.postgres_session_table} WHERE id=%s",
            (h.session_id,))
        remaining = float(cur.fetchone()["remaining"])
        cur.execute("SELECT pg_sleep(%s)", (max(0, remaining) + .05,))
        checked.append(result.task_id)
        return result

    monkeypatch.setattr(recovery, "require_message_recovery_claim", delay_after_verification)
    assert await h.tasks.renew_framework_execution(claimed, 2)
    with pytest.raises(ContinuationLeaseLostError):
        await h.pending_stages.resume_native_continuing(claimed.runtime_owner, modes=h.sessions._mode_registry.list())
    assert checked == [before.task_id]
    assert h.pending_stages.get(h.owner.id, h.session_id) == before
    assert await h.calls.snapshot(h.binding) == budget
    assert await h.store.list_events(h.session_id) == events
    assert h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("loss_count", [1, 2])
async def test_adopted_native_successor_without_new_graph_writes_recovers_original_source(ordinary_pending_message, loss_count):
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    lost_tasks = []
    replacement = successor
    for index in range(loss_count):
        claimed = await h.tasks.claim(replacement.id, worker_id=f"adopted-loss-{index}", expected_binding=h.binding)
        await h.tasks.begin(claimed, resource_id="adopted-loss", fencing_token=4 + index)
        await h.pending_stages.resume_native_continuing(claimed.runtime_owner, modes=h.sessions._mode_registry.list())
        lost = await expire(h, claimed)
        lost_tasks.append(lost)
        replacement = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
        assert replacement is not None and replacement.parent_task_id == lost.id
    await run_delivery(h, replacement.id)
    assert (await h.tasks.get(replacement.id)).status == "completed"
    for lost in lost_tasks:
        assert await h.tasks.get(lost.id) == lost
    assert len(h.pending_requests) == 2 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("changed", ["unknown_model", "pending_write", "new_head", "stage_owner", "old_format", "job"])
async def test_adopted_native_pending_drift_never_reuses_old_checkpoint(ordinary_pending_message, changed):
    import json
    from langgraph.checkpoint.base import empty_checkpoint
    from psycopg import sql
    from src.runtime.framework_message_stages import message_stage_table
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    claimed = await h.tasks.claim(successor.id, worker_id="adopted-drift", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="adopted-drift", fencing_token=4)
    await h.pending_stages.resume_native_continuing(claimed.runtime_owner, modes=h.sessions._mode_registry.list())
    lost = await expire(h, claimed)
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    proof = stage.recoveries[-1].native_pending_proof
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        if changed == "unknown_model":
            cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{phase}}','\"unknown\"'::jsonb) "
                "WHERE binding_id=%s", (h.binding.binding_id,))
        elif changed == "job":
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET summary='changed after adoption' "
                "WHERE session_id=%s AND turn_id=%s", (h.session_id, h.binding.turn_id))
        elif changed in {"stage_owner", "old_format"}:
            raw = stage.model_dump(mode="json")
            if changed == "stage_owner":
                raw["owner_attempt_id"] = "foreign-attempt"
            else:
                raw["schema_version"] = 49
                for link in raw["recoveries"]:
                    link.pop("native_event_references", None)
            cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE task_id=%s",
                (json.dumps(raw), h.owner.id))
        else:
            table = sql.Identifier(h.settings.deep_agents.checkpoint_schema,
                "checkpoint_writes" if changed == "pending_write" else "checkpoints").as_string()
            parameters = (h.binding.thread_id, h.binding.checkpoint_namespace, proof["checkpoint_id"])
            if changed == "pending_write":
                cur.execute(f"UPDATE {table} SET channel='__error__' WHERE thread_id=%s AND checkpoint_ns=%s "
                    "AND checkpoint_id=%s AND channel='messages'", parameters)
            else:
                new_id = empty_checkpoint()["id"]
                cur.execute(f"INSERT INTO {table}(thread_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id,type,checkpoint,metadata) "
                    "SELECT thread_id,checkpoint_ns,%s,checkpoint_id,type,jsonb_set(checkpoint,'{id}',%s::jsonb),metadata "
                    f"FROM {table} WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s",
                    (new_id, json.dumps(new_id), *parameters))
        assert cur.rowcount > 0
    before = h.pending_stages.get(h.owner.id, h.session_id)
    jobs = await h.jobs.list_jobs(h.session_id)
    assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) is None
    assert h.pending_stages.get(h.owner.id, h.session_id) == before
    assert await h.tasks.get(lost.id) == lost
    assert await h.jobs.list_jobs(h.session_id) == jobs
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.parent_task_id == lost.id]
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("field", ["pending_sha256", "native_pending_proof"])
async def test_repeated_native_pending_claim_rejects_checkpoint_lineage_drift(ordinary_pending_message, field):
    import json

    from src.runtime.framework_message_stages import message_stage_table
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
    claimed = await h.tasks.claim(successor.id, worker_id="lineage-loss", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="lineage-loss", fencing_token=4)
    await expire(h, claimed)
    replacement = await h.tasks.ensure_framework_message_recovery(successor.id, native_reader=reader)
    assert replacement is not None
    raw = h.pending_stages.get(h.owner.id, h.session_id).model_dump(mode="json")
    if field == "pending_sha256":
        raw["recoveries"][0][field] = "0" * 64
    else:
        raw["recoveries"][0][field]["checkpoint_id"] = "foreign-checkpoint"
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE task_id=%s",
            (json.dumps(raw), h.owner.id))
    rejected = await h.tasks.claim(replacement.id, worker_id="must-reject", expected_binding=h.binding)
    assert rejected.status == "recovery_required" and rejected.attempt_no == 0
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("kill_point", ["before_message_execution", "after_native_adoption"])
async def test_killed_ordinary_recovery_worker_gets_a_new_successor_after_natural_expiry(
    ordinary_pending_message, root_budget_provider, kill_point, caplog,
):
    from time import monotonic

    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    transport, (url, requests) = root_budget_provider
    original_task = await h.tasks.get(h.owner.id)
    original_jobs = deepcopy(h.pending_original_jobs)
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:ordinary-recovery-kill:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    await queue.connect()
    processes = []

    def start_worker(worker_id, *, pause_at="none", recovery_mode=None):
        worker = multiprocessing.get_context("spawn").Process(
            target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, pause_at, recovery_mode,
                "inspect_value", True, transport, url, worker_id),
        )
        processes.append(worker)
        worker.start()
        return worker

    async def join_worker(worker):
        await asyncio.to_thread(worker.join, 90)
        assert worker.exitcode == 0, f"Recovery Worker did not finish: pid={worker.pid}, exitcode={worker.exitcode}"

    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
        assert successor is not None and successor.operation == "message_recover"
        assert await h.outbox.relay_once(queue) == 1
        killed = start_worker("ordinary-recovery-killed", pause_at=kill_point)
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=killed)
        running = await h.tasks.get(successor.id)
        assert running.status == "running" and running.attempt_no == 1
        adopted_stage = h.pending_stages.get(h.owner.id, h.session_id)
        assert (adopted_stage.owner_attempt_id == running.attempt_id) == (kill_point == "after_native_adoption")
        assert len(requests) == 1
        killed.terminate()
        await asyncio.to_thread(killed.join, 10)
        assert killed.exitcode is not None and killed.exitcode != 0

        # Observe the original deadlines; do not renew(0), change TTL, or reset a task.
        lease_key = h.resources._lease_key("agent", f"turn:{successor.id}")
        deadline = monotonic() + max(h.settings.orchestration.turn_execution_lease_seconds,
            h.settings.orchestration.resource_default_lease_seconds) + 30
        while True:
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"SELECT (metadata->>'turn_lease_expires_at')::timestamptz <= clock_timestamp() AS expired "
                    f"FROM {h.settings.database.postgres_session_table} WHERE id=%s", (h.session_id,))
                session_expired = cur.fetchone()["expired"]
            remaining_ms = await h.redis.pttl(lease_key)
            if session_expired and remaining_ms == -2:
                break
            assert monotonic() < deadline, (
                f"Killed Worker leases did not expire naturally: session_expired={session_expired}, "
                f"resource_pttl_ms={remaining_ms}")
            await asyncio.sleep(1)

        terminal = await h.tasks.claim(successor.id, worker_id="natural-expiry-observer", expected_binding=h.binding)
        assert terminal.status == "recovery_required" and terminal.attempt_no == 1
        assert await h.tasks.claim(successor.id, worker_id="late-duplicate",
            expected_binding=h.binding) == terminal
        terminal = await h.tasks.get(successor.id)
        replacement = await h.tasks.ensure_framework_message_recovery(successor.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
        if replacement is None:
            rejection = next((record for record in reversed(caplog.records)
                if record.getMessage() == "framework_message_recovery_not_admitted"), None)
            pytest.fail("Expired native recovery successor was not admitted: "
                f"reason={getattr(rejection, 'reason', None)!r}, "
                f"recovery_reason={getattr(rejection, 'recovery_reason', None)!r}, "
                f"error_type={getattr(rejection, 'error_type', None)!r}")
        assert replacement.id != successor.id
        assert replacement.parent_task_id == successor.id and replacement.reference_id == h.owner.id
        assert await h.outbox.relay_once(queue) == 1
        await join_worker(start_worker("ordinary-recovery-replacement", recovery_mode="execution-drain"))
        assert await h.redis.get(f"{h.prefix}:worker-processed:ordinary-recovery-replacement") == "2"
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
        completed = await h.tasks.get(replacement.id)
        assert completed.status == "completed" and completed.result_status == "completed"
        assert await h.tasks.get(h.owner.id) == original_task
        assert await h.tasks.get(successor.id) == terminal
        assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == original_jobs
        assert h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert len(requests) == 2
        budget = await h.calls.snapshot(h.binding)
        assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "completed"
        assert {record["input"]["value"] for record in snapshot.graph_state["tool_results"]} == {"A", "B"}
        assert len(snapshot.graph_state["tool_messages"]) == 2
        await queue.enqueue(outbox(h, successor.id)["payload"])
        await queue.enqueue(outbox(h, replacement.id)["payload"])
        await join_worker(start_worker("ordinary-recovery-killed-ack", recovery_mode="drain"))
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
        assert await h.tasks.get(successor.id) == terminal
        assert await h.tasks.get(replacement.id) == completed
        assert len(requests) == 2
    finally:
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        for process in processes:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_killed_ordinary_recovery_does_not_resend_an_inflight_model_call(
    ordinary_model_response_gate, ordinary_pending_message, root_budget_provider,
):
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import expire

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    entered, release = ordinary_model_response_gate
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:recovery-inflight-model:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    await queue.connect()
    worker = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
        assert successor is not None
        assert await h.outbox.relay_once(queue) == 1
        worker = multiprocessing.get_context("spawn").Process(
            target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none", None,
                "inspect_value", True, transport, url, "recovery-inflight-model"),
        )
        worker.start()
        assert await asyncio.to_thread(entered.wait, 45)
        assert len(requests) == 2 and worker.is_alive()
        running = await h.tasks.get(successor.id)
        before = await h.calls.snapshot(h.binding)
        assert [call.phase for call in before.calls] == ["completed", "invoking"]
        assert running.status == "running" and running.attempt_no == 1
        stage = h.pending_stages.get(h.owner.id, h.session_id)
        assert stage.owner_attempt_id == running.attempt_id
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode not in {None, 0}

        lost = await expire(h, running)
        ledger = await h.calls.snapshot(h.binding)
        assert ledger == before
        jobs = await h.jobs.list_jobs(h.session_id)
        events = await h.store.list_events(h.session_id)
        assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) is None
        assert await h.tasks.get(lost.id) == lost
        assert h.pending_stages.get(h.owner.id, h.session_id) == stage
        assert await h.calls.snapshot(h.binding) == ledger
        assert await h.jobs.list_jobs(h.session_id) == jobs
        assert await h.store.list_events(h.session_id) == events
        assert not [task for task in await h.tasks.list_session(h.session_id) if task.parent_task_id == lost.id]
        assert len(requests) == 2 and h.effects == h.pending_original_effects
    finally:
        release.set()
        if worker is not None:
            if worker.is_alive():
                worker.terminate()
            await asyncio.to_thread(worker.join, 10)
        await queue.close()


@pytest.fixture
def ordinary_model_response_gate(monkeypatch):
    import threading

    from tests import test_framework_chat_models as providers

    provider = providers._provider
    entered, release = threading.Event(), threading.Event()

    def gated_provider(transport, **kwargs):
        first_response = True

        def write_body(handler, raw):
            nonlocal first_response
            if first_response:
                first_response = False
                handler.wfile.write(raw)
                return
            entered.set()
            release.wait(90)

        return provider(transport, write_body=write_body, **kwargs)

    monkeypatch.setattr(providers, "_provider", gated_provider)
    return entered, release


@pytest.fixture
def ordinary_followup_tool_provider(monkeypatch):
    from tests import test_framework_chat_models as providers

    provider = providers._provider
    def followup(transport, **kwargs):
        original_factory = kwargs.pop("response_factory", None)
        if original_factory is None:
            return provider(transport, **kwargs)
        calls = 0
        def response(body):
            nonlocal calls
            calls += 1
            original = original_factory(body)
            if calls == 2:
                result = providers._tool_reply(transport, name="inspect_value", tool_calls=[
                    ("followup-C", "inspect_value", {"value": "C"})])
                if transport == "google_gemini_generate_content":
                    result["responseId"] = original["responseId"]
                else:
                    result["id"] = original["id"]
                return result
            return original
        return provider(transport, response_factory=response, **kwargs)
    monkeypatch.setattr(providers, "_provider", followup)


async def _assert_summary_drift_parked(h, completed, lost, before, jobs, queue, requests, expected_calls):
    assert completed.status == "recovery_required", (completed.status, completed.error_code)
    assert completed.error_code == "FrameworkMessageStageRecoveryRequired"
    events = await h.store.list_events(h.session_id)
    tasks = await h.tasks.list_session(h.session_id)
    assert len(requests) == expected_calls and await h.calls.snapshot(h.binding) == before
    assert await h.outbox.relay_once(queue) == 0
    await run_delivery(h, completed.id)
    assert await h.tasks.list_session(h.session_id) == tasks and await h.tasks.get(lost.id) == lost
    assert await h.store.list_events(h.session_id) == events
    assert await h.jobs.list_jobs(h.session_id) == jobs and h.effects == h.pending_original_effects
    assert len(requests) == expected_calls and await h.calls.snapshot(h.binding) == before
    assert await h.outbox.relay_once(queue) == 0 and not await queue.pending()


@LIVE_RUSTFS
@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider,mode,ordinary_pending_message", [
    *((transport, mode, "archived_reader") for mode in ("continue", "unsaved", "summary-ready", "summary-unsaved")
        for transport in TRANSPORTS),
    *(pytest.param(("openai_chat_completions", 2), mode.replace("summary-", "summary-repeat-"), "archived_repeat_summary",
        id=f"openai_chat_completions-{mode}-archived_repeat_summary")
        for mode in ("summary-ready", "summary-unsaved")),
    *(("openai_chat_completions", mode, "archived_reader") for mode in (
        "unsaved-old-reader", "unsaved-attached", "unattached-upload", "before-reserve", "before-reserve-repeated",
        "before-reserve-settled", "transferred-settled", "transferred-settled-twice",
        "reclaim", "transferred", "claim-proof", "invoking", "old-reader", "main-drift", "summary-skipped")),
], indirect=["root_budget_provider", "ordinary_pending_message"])
async def test_killed_worker_unsent_model_reservation_continues_without_a_second_slot(
    ordinary_pending_message, root_budget_provider, caplog, mode, tmp_path,
):
    import json
    from dataclasses import fields
    from datetime import datetime, timezone
    from langchain_core.messages import messages_to_dict
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.resource_lease_manager import ResourceLease
    from src.runtime.framework_application_projection import _model_hash
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table
    from src.schemas.framework_model_call import model_evidence_prefix
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import expire
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    transport, (url, requests) = root_budget_provider
    summary = mode.startswith("summary-")
    summary_mode = "settled-summary-continue" if summary else None
    initial = await h.calls.snapshot(h.binding)
    repeated = mode.startswith("summary-repeat-")
    prior_count = 2 if repeated else 1
    assert initial.reserved_calls == prior_count
    assert [call.intent.purpose for call in initial.calls] == (["summary", "agent"] if repeated else ["agent"])
    unstored = (summary and mode.endswith("-unsaved")) or mode.startswith("unsaved") or mode == "unattached-upload"
    unreserved = mode.startswith("before-reserve")
    settled_after_recovery = mode in {"before-reserve-settled", "transferred-settled", "transferred-settled-twice"}
    reserve_after_recovery = mode in {"before-reserve-repeated", "before-reserve-settled"}
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:unsent-model:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    storage = ArtifactStorageService(h.settings)
    await queue.connect()
    worker = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
        assert successor is not None and await h.outbox.relay_once(queue) == 1
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding,
                "before_model_reserve" if unreserved else "after_request_upload_intent" if mode == "unattached-upload"
                else "before_request_persist" if unstored else "before_model_send", summary_mode,
                "inspect_value", True, transport, url, "unsent-model-producer"))
        worker.start()
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
        running = await h.tasks.get(successor.id)
        before = await h.calls.snapshot(h.binding)
        assert len(requests) == prior_count and running.status == "running"
        assert before.calls[:prior_count] == initial.calls
        if unreserved:
            assert before.reserved_calls == 1 and before.calls[0].phase == "completed"
        else:
            ready, = [call for call in before.calls if call.phase == "ready"]
            assert ready.intent.purpose == ("summary" if summary else "agent")
            assert ready.intent.summary_source_version == (2 if repeated else None)
            assert (ready.request is None) == unstored and ready.started_at is None
            if unstored:
                uploads = await h.calls.evidence_uploads(h.binding, attempt_id=ready.intent.attempt_id)
                assert [upload.stage for upload in uploads] == (["request"] if mode == "unattached-upload" else [])
            assert not ready.response_observations and not ready.wire_observations
            assert before.reserved_calls == prior_count + 1
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unsettled model facts"):
                    _model_hash(cur, h.settings, h.binding)
        jobs = await h.jobs.list_jobs(h.session_id)
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode not in {None, 0}
        lost = await expire(h, running)
        slot = await h.resources.get(resource_type="agent", resource_id=running.resource_id)
        if slot is not None:
            assert slot["attempt_id"] == running.attempt_id and slot["worker_id"] == running.worker_id
            material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
            material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
            assert await h.resources.retire(ResourceLease(**material))
        if mode == "invoking":
            raw = ready.model_dump(mode="json")
            raw.update(phase="invoking", started_at=ready.created_at.isoformat())
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"UPDATE {h.calls.calls_table} SET record=%s::jsonb WHERE binding_id=%s AND attempt_id=%s",
                    (json.dumps(raw), h.binding.binding_id, ready.intent.attempt_id))
                assert cur.rowcount == 1
            assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) is None
            assert len(requests) == 1 and await h.tasks.get(lost.id) == lost
            return
        resumed = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
        if mode == "unattached-upload":
            assert resumed is None and await h.calls.snapshot(h.binding) == before and len(requests) == 1
            assert await h.outbox.relay_once(queue) == 0
            return
        rejection = next((record for record in reversed(caplog.records)
            if record.getMessage() == "framework_message_recovery_not_admitted"), None)
        assert resumed is not None, ("A proven unsent model attempt needs an exact checkpoint successor; "
            f"reason={getattr(rejection, 'reason', None)!r}")
        pending = await read_pending_message(h.tasks, h.binding, successor.id, native_reader=reader,
            allow_recovery_predecessor=True)
        assert pending.ready_model_call == (None if unreserved else ready) and pending.source.task_id == running.id
        prefix_messages = messages_to_dict(pending.native_read.snapshot.values["messages"])
        stage = h.pending_stages.get(h.owner.id, h.session_id)
        assert stage.schema_version == (56 if unreserved else 55 if unstored else 54)
        link = stage.recoveries[-1]
        if summary:
            from src.runtime.framework_message_pending_reader import pending_recovery_sha256_matches

            assert link.pending_summary_attempt_id == ready.intent.attempt_id
            assert pending_recovery_sha256_matches(pending, link, stage_schema_version=stage.schema_version)
            for changed_id in (None, "different-attempt"):
                altered = link.model_copy(update={"pending_summary_attempt_id": changed_id})
                assert not pending_recovery_sha256_matches(pending, altered, stage_schema_version=stage.schema_version)
        else:
            assert "pending_summary_attempt_id" not in link.model_dump(mode="json")
        assert stage.recoveries[-1].pending_sha256_version == (7 if unreserved else 6 if unstored else 5)
        if mode == "claim-proof":
            raw = stage.model_dump(mode="json")
            raw["recoveries"][-1]["pending_sha256"] = "f" * 64
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                    (json.dumps(raw), h.binding.binding_id))
                assert cur.rowcount == 1
            rejected = await h.tasks.claim(resumed.id, worker_id="ready-proof-drift", expected_binding=h.binding)
            assert rejected.status == "recovery_required" and rejected.error_code == "framework_message_recovery_changed"
            assert rejected.attempt_no == 0 and await h.calls.snapshot(h.binding) == before and len(requests) == 1
            return
        if mode == "reclaim":
            assert await h.outbox.relay_once(queue) == 1
            adopted = await h.tasks.claim(resumed.id, worker_id="ready-adopted-loss", expected_binding=h.binding)
            await h.tasks.begin(adopted, resource_id="ready-adopted-loss", fencing_token=5)
            await h.pending_stages.resume_native_continuing(adopted.runtime_owner, modes=h.sessions._mode_registry.list())
            failed = await expire(h, adopted)
            resumed = await h.tasks.ensure_framework_message_recovery(failed.id, native_reader=reader)
            assert resumed is not None and await h.tasks.get(failed.id) == failed
        assert await h.outbox.relay_once(queue) == 1
        if mode in {"transferred", "unsaved-attached", "transferred-settled",
                    "transferred-settled-twice"} or reserve_after_recovery:
            worker.close()
            if mode == "transferred-settled-twice":
                worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                    args=(h.settings, h.prefix, h.binding, "before_model_send", "settled-model-continue",
                        "inspect_value", True, transport, url, "unsent-model-transfer-twice"))
                worker.start()
                await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
                pre_settle = await h.calls.snapshot(h.binding)
                pre_settle_call, = [call for call in pre_settle.calls
                    if call.intent.attempt_id == ready.intent.attempt_id]
                assert pre_settle_call.phase == "ready" and len(pre_settle_call.reservation_transfers) == 1
                assert len(requests) == 1 and pre_settle.reserved_calls == before.reserved_calls
                intermediate = await h.tasks.get(resumed.id)
                worker.terminate()
                await asyncio.to_thread(worker.join, 10)
                assert worker.exitcode not in {None, 0}
                intermediate_lost = await expire(h, intermediate)
                slot = await h.resources.get(resource_type="agent", resource_id=intermediate.resource_id)
                if slot is not None:
                    assert slot["attempt_id"] == intermediate.attempt_id and slot["worker_id"] == intermediate.worker_id
                    material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
                    material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
                    assert await h.resources.retire(ResourceLease(**material))
                resumed = await h.tasks.ensure_framework_message_recovery(intermediate_lost.id, native_reader=reader)
                assert resumed is not None
                assert await h.outbox.relay_once(queue) == 1
                worker.close()
            worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                args=(h.settings, h.prefix, h.binding,
                    "after_model_settlement" if settled_after_recovery else "before_model_send", "settled-model-continue",
                    "inspect_value", True, transport, url, "unsent-model-transferred"))
            worker.start()
            await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
            transferred = await h.calls.snapshot(h.binding)
            original_ids = {call.intent.attempt_id for call in before.calls if call.phase == "completed"}
            transferred_call, = [call for call in transferred.calls if call.intent.attempt_id not in original_ids]
            assert transferred_call.phase == ("completed" if settled_after_recovery else "ready")
            assert len(transferred_call.reservation_transfers) == (
                2 if mode == "transferred-settled-twice" else 0 if reserve_after_recovery else 1)
            assert transferred_call.request is not None
            assert transferred_call.request.sha256 == transferred_call.intent.request_sha256
            if not reserve_after_recovery:
                assert transferred_call.intent == ready.intent
            assert len(requests) == (2 if settled_after_recovery else 1)
            assert transferred.reserved_calls == before.reserved_calls + int(reserve_after_recovery)
            transfer_owner = await h.tasks.get(resumed.id)
            worker.terminate()
            await asyncio.to_thread(worker.join, 10)
            assert worker.exitcode not in {None, 0}
            transferred_lost = await expire(h, transfer_owner)
            slot = await h.resources.get(resource_type="agent", resource_id=transfer_owner.resource_id)
            if slot is not None:
                assert slot["attempt_id"] == transfer_owner.attempt_id and slot["worker_id"] == transfer_owner.worker_id
                material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
                material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
                assert await h.resources.retire(ResourceLease(**material))
            if mode == "unsaved-attached":
                upload, = await h.calls.evidence_uploads(h.binding, attempt_id=ready.intent.attempt_id)
                assert upload.target == transferred_call.request
                assert upload.origin == transferred_call.reservation_transfers[0].successor
                with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                    cur.execute(f"DELETE FROM {h.calls.uploads_table} WHERE binding_id=%s AND upload_id=%s",
                        (h.binding.binding_id, upload.upload_id))
                    assert cur.rowcount == 1
                try:
                    assert await h.tasks.ensure_framework_message_recovery(transferred_lost.id, native_reader=reader) is None
                    assert await h.calls.snapshot(h.binding) == transferred and len(requests) == (2 if settled_after_recovery else 1)
                    assert await h.outbox.relay_once(queue) == 0
                finally:
                    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                        cur.execute(f"INSERT INTO {h.calls.uploads_table}(binding_id,attempt_id,upload_id,record) "
                            "VALUES (%s,%s,%s,%s::jsonb)", (h.binding.binding_id, ready.intent.attempt_id,
                                upload.upload_id, upload.model_dump_json()))
            if reserve_after_recovery:
                original_stage = h.pending_stages.get(h.owner.id, h.session_id)
                changed_stage = original_stage.model_dump(mode="json")
                changed_stage["recoveries"][-1]["pending_sha256"] = "f" * 64
                with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                    cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                        (json.dumps(changed_stage), h.binding.binding_id))
                    assert cur.rowcount == 1
                try:
                    assert await h.tasks.ensure_framework_message_recovery(transferred_lost.id, native_reader=reader) is None
                    assert await h.calls.snapshot(h.binding) == transferred
                    assert len(requests) == (2 if settled_after_recovery else 1)
                    assert await h.outbox.relay_once(queue) == 0
                finally:
                    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                        cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                            (original_stage.model_dump_json(), h.binding.binding_id))
                        assert cur.rowcount == 1
            resumed = await h.tasks.ensure_framework_message_recovery(transferred_lost.id, native_reader=reader)
            rejection = next((record for record in reversed(caplog.records)
                if record.getMessage() == "framework_message_recovery_not_admitted"), None)
            assert resumed is not None, ("A transferred but unsent reservation needs an exact second successor; "
                f"reason={getattr(rejection, 'reason', None)!r}")
            assert await h.tasks.get(transferred_lost.id) == transferred_lost
            if mode == "unsaved-attached":
                advanced = h.pending_stages.get(h.owner.id, h.session_id)
                assert advanced.schema_version == 55 and advanced.recoveries[-1].pending_sha256_version == 5
            if reserve_after_recovery:
                advanced = h.pending_stages.get(h.owner.id, h.session_id)
                assert advanced.schema_version == (58 if settled_after_recovery else 57)
                assert advanced.recoveries[-1].pending_sha256_version == (4 if settled_after_recovery else 5)
            assert await h.outbox.relay_once(queue) == 1
        check_summary_reader = mode in {"summary-ready", "summary-repeat-ready"} and transport == "openai_chat_completions"
        if (check_summary_reader or mode in {"old-reader", "unsaved-old-reader", "before-reserve"}
            or reserve_after_recovery or settled_after_recovery):
            from pathlib import Path
            from src.runtime.framework_release_archive import archive_release, restore_release
            from tests.test_framework_model_reader_admission import database_state
            from tests.test_framework_release_workers import run_worker

            release_store = tmp_path / "previous-release"
            reference = await asyncio.to_thread(archive_release, Path(__file__).resolve().parents[2], release_store,
                revision="eaf4bddbd" if summary else "0c4ac68bb" if mode in {"transferred-settled", "transferred-settled-twice"} else
                "b1cc6d504" if settled_after_recovery else "b3bbf4eab" if reserve_after_recovery else
                "28bea4076" if unreserved else "58db9db45" if unstored else "4497a4f99")
            source = tmp_path / "previous-source"
            manifest = restore_release(release_store, reference, source)
            assert manifest.environment["worker_capabilities"]["message_stage_max_version"] == (
                66 if summary else 58 if mode in {"transferred-settled", "transferred-settled-twice"}
                else 57 if settled_after_recovery else 56 if reserve_after_recovery else
                55 if unreserved else 54 if unstored else 53)
            assert manifest.environment["worker_capabilities"]["dependency_lock_sha256"] == h.binding.dependency_lock_sha256
            h.settings.deep_agents.enabled = h.settings.deep_agents.checkpoint_enabled = True
            state_before_old, entries = database_state(h), await h.redis.xrange(queue.stream)
            old = await run_worker(h, (release_store, {"old": (source, reference, manifest)}), "old",
                consumer="stage53-ready-reader", group=queue.group)
            assert old["processed"] == old["executions"] == 0
            assert len(entries) == (4 if mode == "transferred-settled-twice" else
                3 if reserve_after_recovery or settled_after_recovery else 2)
            assert old["seen"] == 2
            assert old["message_id"] == entries[-1][0]
            assert json.loads(entries[-1][1]["payload"])["task_id"] == resumed.id
            reason = "framework_message_stage_format_unavailable" if summary else "framework_message_stage_unavailable"
            assert old["reasons"] == [reason] * old["seen"]
            assert database_state(h) == state_before_old and await h.redis.xrange(queue.stream) == entries
            assert len(requests) == (2 if settled_after_recovery else prior_count)
        worker.close()
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none",
                "settled-summary-continue" if mode == "main-drift" or (summary and mode != "summary-skipped")
                else "settled-model-continue",
                "inspect_value", True, transport, url, "unsent-model-successor"))
        worker.start()
        await asyncio.to_thread(worker.join, 90)
        assert worker.exitcode == 0
        completed = await h.tasks.get(resumed.id)
        if mode in {"main-drift", "summary-skipped"}:
            await _assert_summary_drift_parked(h, completed, lost, before, jobs, queue, requests, prior_count)
            return
        assert completed.status == "completed" and completed.result_status == "completed", (
            f"status={completed.status}, result={completed.result_status}, error={completed.error_code}, "
            f"processed={await h.redis.get(f'{h.prefix}:worker-processed:unsent-model-successor')}, "
            f"pending={await queue.pending()}, entries={len(await h.redis.xrange(queue.stream))}")
        after = await h.calls.snapshot(h.binding)
        expected = prior_count + 1 + int(summary)
        assert len(requests) == after.reserved_calls == before.reserved_calls + int(unreserved) + int(summary) == expected
        assert after.policy == before.policy and len(after.calls) == len(before.calls) + int(unreserved) + int(summary) == expected
        if summary:
            assert [bool(request["body"].get("tools")) for request in requests] == (
                [False, True, False, True] if repeated else [True, False, True])
        assert after.calls[:prior_count] == initial.calls
        saved, = [call for call in after.calls if call not in initial.calls
            and (not summary or call.intent.attempt_id == ready.intent.attempt_id)]
        if unreserved:
            assert saved.request is not None and saved.request.sha256 == saved.intent.request_sha256
            if reserve_after_recovery:
                assert saved.intent == transferred_call.intent and saved.request == transferred_call.request
                assert saved.created_at == transferred_call.created_at
        elif unstored:
            assert ready.request is None and saved.request is not None
            assert saved.request.sha256 == ready.intent.request_sha256
        else:
            assert saved.request == ready.request
        if not unreserved:
            assert saved.intent == ready.intent and saved.created_at == ready.created_at
        expected_transfers = (2 if mode == "transferred-settled-twice" else
            int(reserve_after_recovery and not settled_after_recovery) if unreserved else
            2 if mode in {"transferred", "unsaved-attached"} else 1)
        assert saved.phase == "completed"
        if settled_after_recovery:
            assert after == transferred and saved == transferred_call
        else:
            assert saved.owner_task_id == resumed.id
        assert len(saved.reservation_transfers) == expected_transfers
        if expected_transfers:
            assert saved.reservation_transfers[0].predecessor.owner_attempt_id == (
                transfer_owner.attempt_id if reserve_after_recovery else running.attempt_id)
        assert await h.tasks.get(lost.id) == lost and await h.jobs.list_jobs(h.session_id) == jobs
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "completed" and snapshot.graph_state["framework_messages"][:len(prefix_messages)] == prefix_messages
        from src.application.models.framework_model_evidence import FrameworkModelEvidence

        final_call = after.calls[-1]
        assert final_call.intent.purpose == "agent" and final_call.phase == "completed"
        assert (final_call != saved) == summary
        response = next(item for item in final_call.response_observations
            if item.observation_id == final_call.settled_response_id)
        payload = await FrameworkModelEvidence(objects=storage).read_response(h.binding, final_call.intent, response.response)
        assert snapshot.graph_state["framework_messages"] == prefix_messages + payload["data"]["messages"]
        assert h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None and not await queue.pending()
        events = await h.store.list_events(h.session_id)
        await run_delivery(h, resumed.id)
        assert await h.tasks.get(resumed.id) == completed and await h.calls.snapshot(h.binding) == after
        assert len(requests) == expected and await h.store.list_events(h.session_id) == events
    finally:
        if worker is not None:
            if worker.is_alive():
                worker.terminate()
            await asyncio.to_thread(worker.join, 10)
            worker.close()
        for upload in await h.calls.evidence_uploads(h.binding):
            assert upload.target.storage_uri.startswith(f"rustfs://{h.settings.storage.rustfs_bucket}/"
                f"{model_evidence_prefix(h.binding.binding_id, upload.intent.attempt_id, upload.upload_id)}/")
            await storage.delete_object_uri(upload.target.storage_uri)
            assert await storage.read_object_uri_if_exists(upload.target.storage_uri) is None
        await storage.close()
        await queue.close()


@LIVE_RUSTFS
@pytest.mark.asyncio
@pytest.mark.parametrize("ordinary_pending_message", ["archived_reader"], indirect=True)
@pytest.mark.parametrize("root_budget_provider,mode", [*((transport, "continue") for transport in TRANSPORTS),
    *(("openai_chat_completions", mode) for mode in ("reclaim", "claim-source", "claim-proof", "stage-owner", "old-reader")),
], indirect=["root_budget_provider"])
async def test_recovery_worker_new_settled_tools_checkpoint_gets_an_exact_successor(
    ordinary_followup_tool_provider, ordinary_pending_message, root_budget_provider, mode, tmp_path,
):
    import json
    from dataclasses import fields
    from datetime import datetime, timezone
    from langchain_core.messages import messages_to_dict
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.resource_lease_manager import ResourceLease
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table
    from src.runtime.framework_event_completion import read_pending_tool_event_tail
    from src.schemas.framework_model_call import model_evidence_prefix
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import expire
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:new-tools-checkpoint:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    storage = ArtifactStorageService(h.settings)
    await queue.connect()
    worker = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
        assert successor is not None and await h.outbox.relay_once(queue) == 1
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "after_safe_job_settlement", "settled-model-continue",
                "inspect_value", True, transport, url, "new-tools-producer"))
        worker.start()
        try:
            await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
        except TimeoutError as exc:
            task = await h.tasks.get(successor.id)
            observed_jobs = await h.jobs.list_jobs(h.session_id)
            exc.add_note(f"New-tools gate: task_status={task.status}, result_status={task.result_status}, "
                f"error_code={task.error_code}, requests={len(requests)}, "
                f"jobs={[(job.input_payload.get('value'), job.status.value) for job in observed_jobs]}")
            raise
        running = await h.tasks.get(successor.id)
        assert running.status == "running" and len(requests) == 2
        budget = await h.calls.snapshot(h.binding)
        assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
        jobs = await h.jobs.list_jobs(h.session_id)
        assert len(jobs) == 3 and all(job.status.value == "completed" for job in jobs)
        assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
        original = await read_pending_message(h.tasks, h.binding, successor.id, native_reader=reader)
        assert original.source.task_id == running.id and original.native_read.snapshot.next == ("tools",)
        assert original.native_read.proof.model_dump(mode="json") != h.pending_stages.get(
            h.owner.id, h.session_id).recoveries[-1].native_pending_proof
        prefix_messages = messages_to_dict(original.native_read.snapshot.values["messages"])
        original_requests = deepcopy(requests)
        c_job, = [job for job in jobs if job.input_payload["value"] == "C"]
        c_request, = [event for event in original.event_log if event["type"] == "tool.execution_requested"
            and event["payload"].get("call_id") == c_job.call_id]
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="duplicated in its checkpoint prefix"):
                read_pending_tool_event_tail(cur, h.settings, h.binding, original.checkpoint_event_prefix,
                    original.native_read, jobs, prefix_event_log=[*original.event_log, deepcopy(c_request)])
        # Both an earlier replay callback and the current batch's tail remain
        # authenticated against their original rows, despite batch scoping.
        for event_id in (original.checkpoint_event_prefix.events[-1].event_id, c_request["id"]):
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"SELECT payload FROM {h.settings.database.postgres_event_table} WHERE session_id=%s AND id=%s",
                    (h.session_id, event_id))
                saved_payload = cur.fetchone()["payload"]
                cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=payload || %s::jsonb "
                    "WHERE session_id=%s AND id=%s", (json.dumps({"call_id": "foreign-call"}), h.session_id, event_id))
                assert cur.rowcount == 1
            try:
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    await read_pending_message(h.tasks, h.binding, successor.id, native_reader=reader)
            finally:
                with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                    cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=%s::jsonb "
                        "WHERE session_id=%s AND id=%s", (json.dumps(saved_payload), h.session_id, event_id))
                    assert cur.rowcount == 1
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode not in {None, 0}
        lost = await expire(h, running)
        slot = await h.resources.get(resource_type="agent", resource_id=running.resource_id)
        if slot is not None:
            assert slot["attempt_id"] == running.attempt_id and slot["worker_id"] == running.worker_id
            material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
            material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
            assert await h.resources.retire(ResourceLease(**material))
        resumed = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
        assert resumed is not None, "An advanced settled tools checkpoint needs its own exact producer proof"
        assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) == resumed
        stage = h.pending_stages.get(h.owner.id, h.session_id)
        assert stage.schema_version == 53 and stage.recoveries[-1].pending_source == original.source
        if mode in {"claim-source", "claim-proof", "stage-owner"}:
            raw = stage.model_dump(mode="json")
            if mode == "claim-source":
                raw["recoveries"][-1]["pending_source"]["attempt_id"] = "foreign-attempt"
            elif mode == "claim-proof":
                raw["recoveries"][-1]["pending_sha256"] = "f" * 64
            else:
                raw["owner_attempt_id"] = "foreign-stage-owner"
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                    (json.dumps(raw), h.binding.binding_id))
                assert cur.rowcount == 1
            rejected = await h.tasks.claim(resumed.id, worker_id="advanced-source-drift", expected_binding=h.binding)
            assert rejected.status == "recovery_required" and rejected.error_code == "framework_message_recovery_changed"
            assert rejected.attempt_no == 0 and await h.calls.snapshot(h.binding) == budget
            assert len(requests) == 2 and await h.jobs.list_jobs(h.session_id) == jobs
            return
        if mode == "reclaim":
            assert await h.outbox.relay_once(queue) == 1
            adopted = await h.tasks.claim(resumed.id, worker_id="new-tools-adopted-loss", expected_binding=h.binding)
            await h.tasks.begin(adopted, resource_id="new-tools-adopted-loss", fencing_token=5)
            await h.pending_stages.resume_native_continuing(adopted.runtime_owner, modes=h.sessions._mode_registry.list())
            failed = await expire(h, adopted)
            resumed = await h.tasks.ensure_framework_message_recovery(failed.id, native_reader=reader)
            assert resumed is not None and h.pending_stages.get(h.owner.id, h.session_id).recoveries[-1].pending_source == original.source
        assert await h.outbox.relay_once(queue) == 1
        if mode == "old-reader":
            from pathlib import Path
            from src.runtime.framework_release_archive import archive_release, restore_release
            from tests.test_framework_model_reader_admission import database_state
            from tests.test_framework_release_workers import run_worker

            release_store = tmp_path / "stage52-release"
            reference = await asyncio.to_thread(archive_release, Path(__file__).resolve().parents[2], release_store,
                revision="fd1f27016")
            source = tmp_path / "stage52-source"
            manifest = restore_release(release_store, reference, source)
            assert manifest.environment["worker_capabilities"]["message_stage_max_version"] == 52
            assert manifest.environment["worker_capabilities"]["dependency_lock_sha256"] == h.binding.dependency_lock_sha256
            h.settings.deep_agents.enabled = h.settings.deep_agents.checkpoint_enabled = True
            state_before_old, entries = database_state(h), await h.redis.xrange(queue.stream)
            old = await run_worker(h, (release_store, {"old": (source, reference, manifest)}), "old",
                consumer="stage52-tools-reader", group=queue.group)
            assert old["processed"] == old["executions"] == 0 and old["seen"] == len(entries) == 2
            assert old["reasons"] == ["framework_message_stage_unavailable"] * 2
            assert database_state(h) == state_before_old and await h.redis.xrange(queue.stream) == entries
            assert len(requests) == 2
        worker.close()
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none", "settled-model-continue",
                "inspect_value", True, transport, url, "new-tools-successor"))
        worker.start()
        await asyncio.to_thread(worker.join, 90)
        assert worker.exitcode == 0
        completed = await h.tasks.get(resumed.id)
        assert completed.status == "completed" and completed.result_status == "completed", completed.error_code
        assert await h.tasks.get(lost.id) == lost
        assert await h.jobs.list_jobs(h.session_id) == jobs
        assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
        assert len(requests) == 3 and requests[:2] == original_requests
        after = await h.calls.snapshot(h.binding)
        assert len(after.calls) == 3
        by_attempt = {call.intent.attempt_id: call for call in after.calls}
        assert all(by_attempt.get(call.intent.attempt_id) == call for call in budget.calls)
        added, = [call for call in after.calls if call.intent.attempt_id not in {
            original_call.intent.attempt_id for original_call in budget.calls}]
        assert added.phase == "completed" and added.owner_task_id == resumed.id
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "completed"
        assert snapshot.graph_state["framework_messages"][:len(prefix_messages)] == prefix_messages
        assert len(snapshot.graph_state["tool_messages"]) == 3
        assert not await queue.pending()
        final_events = await h.store.list_events(h.session_id)
        await run_delivery(h, resumed.id)
        assert await h.tasks.get(resumed.id) == completed
        assert await h.store.get_latest_snapshot(h.session_id) == snapshot
        assert await h.store.list_events(h.session_id) == final_events
        assert len(requests) == 3 and await h.calls.snapshot(h.binding) == after
    finally:
        if worker is not None:
            if worker.is_alive():
                worker.terminate()
            await asyncio.to_thread(worker.join, 10)
            worker.close()
        for upload in await h.calls.evidence_uploads(h.binding):
            assert upload.target.storage_uri.startswith(f"rustfs://{h.settings.storage.rustfs_bucket}/"
                f"{model_evidence_prefix(h.binding.binding_id, upload.intent.attempt_id, upload.upload_id)}/")
            await storage.delete_object_uri(upload.target.storage_uri)
            assert await storage.read_object_uri_if_exists(upload.target.storage_uri) is None
        await storage.close()
        await queue.close()


@LIVE_RUSTFS
@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider,recover,ordinary_pending_message", [
    *((transport, True, "archived_reader") for transport in TRANSPORTS),
    *(("openai_chat_completions", mode, "archived_reader") for mode in (
        False, "reclaim", "claim-proof", "claim-source", "claim-ledger", "old-reader", "summary-position",
        "summary-drift", "summary-and-main", "summary-skipped")),
    pytest.param(("openai_chat_completions", 2), "summary-position", "archived_repeat_summary",
        id="openai_chat_completions-summary-position-archived_repeat_summary"),
], indirect=["root_budget_provider", "ordinary_pending_message"])
async def test_killed_worker_settled_model_has_exact_pending_originals(
    ordinary_pending_message, root_budget_provider, monkeypatch, recover, tmp_path, caplog,
):
    import json

    from langchain_core.messages import messages_to_dict
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.schemas.framework_model_call import model_evidence_prefix
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:settled-model-read:v2"
    initial = await h.calls.snapshot(h.binding)
    paired = recover == "summary-and-main"
    selected_summary = recover in {"summary-position", "summary-skipped"}
    expected_calls = initial.reserved_calls + 1 + int(paired)
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    storage = ArtifactStorageService(h.settings)
    await queue.connect()
    worker = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader)
        rejected = [item.reason for item in caplog.records
            if item.getMessage() == "framework_message_recovery_not_admitted"]
        assert successor is not None, rejected
        assert await h.outbox.relay_once(queue) == 1
        worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "after_summary_and_main" if paired else "after_model_settlement",
                "settled-summary-continue" if paired or selected_summary else None,
                "inspect_value", True, transport, url, "settled-model-worker"))
        worker.start()
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
        running = await h.tasks.get(successor.id)
        assert running.status == "running" and len(requests) == expected_calls
        before = await h.calls.snapshot(h.binding)
        assert [call.phase for call in before.calls] == ["completed"] * expected_calls
        assert before.calls[:initial.reserved_calls] == initial.calls
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode not in {None, 0}
        stage = h.pending_stages.get(h.owner.id, h.session_id)
        jobs = await h.jobs.list_jobs(h.session_id)
        events = await h.store.list_events(h.session_id)
        if paired:
            from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
            from tests.test_framework_approval_recovery import expire

            assert [item.intent.purpose for item in before.calls] == ["agent", "summary", "agent"]
            assert [bool(item["body"].get("tools")) for item in requests] == [True, False, True]
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unique unchanged checkpoint prefix"):
                await read_pending_message(h.tasks, h.binding, successor.id, native_reader=reader)
            lost = await expire(h, running)
            assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) is None
            assert await h.outbox.relay_once(queue) == 0
            assert await h.tasks.get(lost.id) == lost and await h.calls.snapshot(h.binding) == before
            assert await h.jobs.list_jobs(h.session_id) == jobs and len(requests) == expected_calls
            assert h.effects == h.pending_original_effects
            return
        if selected_summary:
            call = before.calls[-1]
            assert call.intent.purpose == "summary"
            repeated = initial.reserved_calls == 2
            assert call.intent.summary_source_version == (2 if repeated else None)
            assert call.phase == "completed" and call.settled_response_id is not None
            assert call.intent.logical_call_id not in {item.intent.logical_call_id for item in initial.calls}
            assert len(requests) == expected_calls
            original = await read_pending_message(h.tasks, h.binding, successor.id, native_reader=reader)
            assert original.completed_model_call == call
            if repeated:
                previous = original.native_read.snapshot.values["_summarization_event"]
                assert previous["summary_message"].id is None
                assert call.intent.summary_source_message_ids[:previous["cutoff_index"]] == (
                    initial.calls[0].intent.summary_source_message_ids)
            assert original.execution_authority is False
            assert original.completed_model_response.result
            from dataclasses import fields
            from datetime import datetime, timezone
            from src.runtime.resource_lease_manager import ResourceLease
            from tests.test_framework_approval_recovery import expire

            lost = await expire(h, running)
            slot = await h.resources.get(resource_type="agent", resource_id=running.resource_id)
            if slot is not None:
                assert slot["attempt_id"] == running.attempt_id and slot["worker_id"] == running.worker_id
                material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
                material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
                assert await h.resources.retire(ResourceLease(**material))
            resumed = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
            rejection = next((item for item in reversed(caplog.records)
                if item.getMessage() == "framework_message_recovery_not_admitted"), None)
            assert resumed is not None, (
                "An exact settled summary needs native continuation without resend: "
                f"{getattr(rejection, 'reason', None)}")
            assert await h.calls.snapshot(h.binding) == before and len(requests) == expected_calls
            assert await h.jobs.list_jobs(h.session_id) == jobs
            assert await h.outbox.relay_once(queue) == 1
            worker.close()
            worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                args=(h.settings, h.prefix, h.binding, "none",
                    "settled-model-continue" if recover == "summary-skipped" else "settled-summary-continue",
                    "inspect_value", True, transport, url, "settled-summary-successor"))
            worker.start()
            await asyncio.to_thread(worker.join, 90)
            assert worker.exitcode == 0
            completed = await h.tasks.get(resumed.id)
            if recover == "summary-skipped":
                await _assert_summary_drift_parked(h, completed, lost, before, jobs, queue, requests, expected_calls)
                return
            assert completed.status == completed.result_status == "completed", (
                completed.status, completed.waiting_reason, completed.error_code)
            assert await h.tasks.get(lost.id) == lost
            after = await h.calls.snapshot(h.binding)
            assert len(after.calls) == len(before.calls) + 1
            assert all(item in after.calls for item in before.calls)
            assert [item for item in after.calls if item.intent.purpose == "summary"] == [
                item for item in before.calls if item.intent.purpose == "summary"]
            assert all(item.phase == "completed" for item in after.calls)
            assert len(requests) == expected_calls + 1, "Settled summary was sent again or the normal model did not run"
            assert requests[-1]["body"].get("tools")
            assert await h.jobs.list_jobs(h.session_id) == jobs
            assert h.effects == h.pending_original_effects
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.stage == "completed"
            assert not await queue.pending()
            completed_events = await h.store.list_events(h.session_id)
            assert all(next(item for item in completed_events if item.id == event.id) == event for event in events)
            assert len([event for event in completed_events if event.type == "runtime.turn_completed"
                and event.payload.get("turn_id") == h.binding.turn_id]) == 1
            await run_delivery(h, resumed.id)
            assert await h.tasks.get(resumed.id) == completed
            assert await h.store.get_latest_snapshot(h.session_id) == snapshot
            assert await h.store.list_events(h.session_id) == completed_events
            assert await h.calls.snapshot(h.binding) == after and len(requests) == expected_calls + 1
            return
        from src.runtime.framework_message_pending_reader import read_settled_model_pending

        original = await read_settled_model_pending(h.tasks, h.binding, successor.id, native_reader=reader)
        assert original.execution_authority is False
        assert original.source.task_id == successor.id and original.source.attempt_id == running.attempt_id
        assert original.native_read.proof.next_nodes == ("model",)
        assert original.model_call in before.calls and original.model_call.settled_response_id is not None
        assert messages_to_dict(original.response.result) == json.loads(
            await h.redis.get(f"{h.prefix}:settled-model-oracle"))
        _assert_settled_model_rejections(original, before)
        from src.application.models.framework_model_evidence import FrameworkModelEvidence
        from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

        call = original.model_call
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            cur.execute(f"SELECT record FROM {h.calls.calls_table} WHERE binding_id=%s AND attempt_id=%s",
                (h.binding.binding_id, call.intent.attempt_id))
            saved_record = cur.fetchone()["record"]
        read_response = FrameworkModelEvidence.read_response

        async def changed_after_response_read(evidence, *args):
            payload = await read_response(evidence, *args)
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"UPDATE {h.calls.calls_table} "
                    "SET record=jsonb_set(record,'{intent,purpose}',%s::jsonb) "
                    "WHERE binding_id=%s AND attempt_id=%s",
                    (json.dumps("summary"), h.binding.binding_id, call.intent.attempt_id))
                assert cur.rowcount == 1
            return payload

        try:
            with monkeypatch.context() as changed:
                changed.setattr(FrameworkModelEvidence, "read_response", changed_after_response_read)
                with pytest.raises(FrameworkMessageStageRecoveryRequired, match="changed during native or object reads"):
                    await read_settled_model_pending(h.tasks, h.binding, successor.id, native_reader=reader)
        finally:
            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(f"UPDATE {h.calls.calls_table} SET record=%s::jsonb "
                    "WHERE binding_id=%s AND attempt_id=%s",
                    (json.dumps(saved_record), h.binding.binding_id, call.intent.attempt_id))
                assert cur.rowcount == 1
        assert await h.redis.get(f"{h.prefix}:settled-model-consumed") == "original-response"
        assert await h.calls.snapshot(h.binding) == before
        assert h.pending_stages.get(h.owner.id, h.session_id) == stage
        assert await h.jobs.list_jobs(h.session_id) == jobs
        assert await h.store.list_events(h.session_id) == events
        assert len(requests) == 2 and h.effects == h.pending_original_effects
        if recover:
            from dataclasses import fields
            from datetime import datetime, timezone
            from src.runtime.resource_lease_manager import ResourceLease
            from tests.test_framework_approval_recovery import expire

            lost = await expire(h, running)
            # This fixture confirms process death and retires only its exact
            # unbound logical slot; natural lease/reap is a separate gate.
            slot = await h.resources.get(resource_type="agent", resource_id=running.resource_id)
            if slot is not None:
                assert slot["attempt_id"] == running.attempt_id and slot["worker_id"] == running.worker_id
                material = {field.name: slot.get(field.name) for field in fields(ResourceLease)}
                material["lease_expire_at"] = datetime.fromtimestamp(slot["lease_expire_at_ms"] / 1000, timezone.utc)
                assert await h.resources.retire(ResourceLease(**material))
            resumed = await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader)
            assert resumed is not None, "Settled model checkpoint needs an admitted successor without resend"
            assert await h.tasks.ensure_framework_message_recovery(lost.id, native_reader=reader) == resumed
            model_stage = h.pending_stages.get(h.owner.id, h.session_id)
            assert model_stage.schema_version == 52
            assert model_stage.recoveries[-1].pending_source == original.source
            if isinstance(recover, str) and recover.startswith("claim-"):
                from src.runtime.framework_message_stages import message_stage_table

                with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                    if recover == "claim-ledger":
                        cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{intent,purpose}}',"
                            "'\"summary\"'::jsonb) WHERE binding_id=%s AND attempt_id=%s",
                            (h.binding.binding_id, call.intent.attempt_id))
                    else:
                        raw = model_stage.model_dump(mode="json")
                        if recover == "claim-proof":
                            raw["recoveries"][-1]["pending_sha256"] = "f" * 64
                        else:
                            raw["recoveries"][-1]["pending_source"]["attempt_id"] = "foreign-attempt"
                        cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
                            (json.dumps(raw), h.binding.binding_id))
                    assert cur.rowcount == 1
                try:
                    rejected = await h.tasks.claim(resumed.id, worker_id="model-claim-drift", expected_binding=h.binding)
                    assert rejected.status == "recovery_required"
                    assert rejected.error_code == "framework_message_recovery_changed"
                finally:
                    if recover == "claim-ledger":
                        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                            cur.execute(f"UPDATE {h.calls.calls_table} SET record=%s::jsonb "
                                "WHERE binding_id=%s AND attempt_id=%s",
                                (json.dumps(saved_record), h.binding.binding_id, call.intent.attempt_id))
                            assert cur.rowcount == 1
                assert (await h.tasks.get(resumed.id)).attempt_no == 0
                assert await h.tasks.get(lost.id) == lost
                assert await h.jobs.list_jobs(h.session_id) == jobs
                assert len(requests) == 2 and h.effects == h.pending_original_effects
                return
            if recover == "reclaim":
                assert await h.outbox.relay_once(queue) == 1
                adopted = await h.tasks.claim(resumed.id, worker_id="model-adopted-loss", expected_binding=h.binding)
                await h.tasks.begin(adopted, resource_id="model-adopted-loss", fencing_token=5)
                await h.pending_stages.resume_native_continuing(adopted.runtime_owner,
                    modes=h.sessions._mode_registry.list())
                failed = await expire(h, adopted)
                resumed = await h.tasks.ensure_framework_message_recovery(failed.id, native_reader=reader)
                assert resumed is not None
                assert h.pending_stages.get(h.owner.id, h.session_id).recoveries[-1].pending_source == original.source
            assert await h.outbox.relay_once(queue) == 1
            if recover == "old-reader":
                from src.runtime.framework_release_archive import archive_release, restore_release
                from tests.test_framework_model_reader_admission import database_state
                from tests.test_framework_release_workers import run_worker
                from pathlib import Path

                release_store = tmp_path / "stage51-release"
                reference = await asyncio.to_thread(archive_release, Path(__file__).resolve().parents[2],
                    release_store, revision="2c390bace")
                source = tmp_path / "stage51-source"
                manifest = restore_release(release_store, reference, source)
                assert manifest.environment["worker_capabilities"]["message_stage_max_version"] == 51
                assert manifest.environment["worker_capabilities"]["dependency_lock_sha256"] == h.binding.dependency_lock_sha256
                h.settings.deep_agents.enabled = h.settings.deep_agents.checkpoint_enabled = True
                state_before_old = database_state(h)
                entries = await h.redis.xrange(queue.stream)
                old = await run_worker(h, (release_store, {"old": (source, reference, manifest)}), "old",
                    consumer="stage51-model-reader", group=queue.group)
                assert old["processed"] == old["executions"] == 0 and old["seen"] == len(entries) == 2
                assert old["reasons"] == ["framework_message_stage_unavailable"] * 2
                assert database_state(h) == state_before_old
                assert await h.redis.xrange(queue.stream) == entries
                assert len(requests) == 2 and await h.calls.snapshot(h.binding) == before
            worker.close()
            worker = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                args=(h.settings, h.prefix, h.binding, "none",
                    "settled-summary-continue" if recover == "summary-drift" else "settled-model-continue",
                    "inspect_value", True, transport, url, "settled-model-successor"))
            worker.start()
            await asyncio.to_thread(worker.join, 90)
            assert worker.exitcode == 0
            completed = await h.tasks.get(resumed.id)
            if recover == "summary-drift":
                await _assert_summary_drift_parked(h, completed, lost, before, jobs, queue, requests, expected_calls)
                return
            assert completed.status == "completed" and completed.result_status == "completed", (
                completed.status, completed.waiting_reason, completed.error_code)
            assert await h.tasks.get(lost.id) == lost
            assert await h.calls.snapshot(h.binding) == before
            assert await h.jobs.list_jobs(h.session_id) == jobs
            assert len(requests) == 2 and h.effects == h.pending_original_effects
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.stage == "completed"
            expected_messages = messages_to_dict(original.native_read.snapshot.values["messages"]) + json.loads(
                await h.redis.get(f"{h.prefix}:settled-model-oracle"))
            assert snapshot.graph_state["framework_messages"] == expected_messages
            assert not await queue.pending()
            completed_events = await h.store.list_events(h.session_id)
            assert len([event for event in completed_events if event.type == "runtime.turn_completed"
                and event.payload.get("turn_id") == h.binding.turn_id]) == 1
            assert all(next(item for item in completed_events if item.id == event.id) == event for event in events)
            await run_delivery(h, resumed.id)
            assert await h.tasks.get(resumed.id) == completed
            assert await h.store.get_latest_snapshot(h.session_id) == snapshot
            assert await h.store.list_events(h.session_id) == completed_events
            assert len(requests) == 2 and await h.calls.snapshot(h.binding) == before
    finally:
        if worker is not None:
            if worker.is_alive():
                worker.terminate()
            await asyncio.to_thread(worker.join, 10)
            worker.close()
        for upload in await h.calls.evidence_uploads(h.binding):
            assert upload.target.storage_uri.startswith(
                f"rustfs://{h.settings.storage.rustfs_bucket}/"
                f"{model_evidence_prefix(h.binding.binding_id, upload.intent.attempt_id, upload.upload_id)}/")
            await storage.delete_object_uri(upload.target.storage_uri)
            assert await storage.read_object_uri_if_exists(upload.target.storage_uri) is None
        await storage.close()
        await queue.close()


def _assert_settled_model_rejections(original, budget):
    from dataclasses import replace
    from src.application.models.framework_model_budget_projection import read_model_budget_material
    from src.runtime.framework_message_pending_reader import require_settled_pending_model_call
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    prefix = read_model_budget_material(original.source.binding,
        original.checkpoint_event_prefix.root_model_budget_material)
    index = next(i for i, call in enumerate(budget.calls)
        if call.intent.attempt_id == original.model_call.intent.attempt_id)
    for changed in ("phase", "owner_epoch", "owner_task_id", "owner_attempt_id", "logical_call_id",
                    "purpose", "configuration", "selected", "extra_call", "prefix", "task_result", "task_error",
                    "task_id", "task_child"):
        candidate = budget.model_copy(deep=True)
        previous = prefix.model_copy(deep=True)
        native = original.native_read
        call = candidate.calls[index]
        if changed == "phase":
            candidate.calls[index] = call.model_copy(update={"phase": "invoking"})
        elif changed in {"owner_epoch", "owner_task_id", "owner_attempt_id"}:
            candidate.calls[index] = call.model_copy(update={
                changed: call.owner_epoch + 1 if changed == "owner_epoch" else "foreign-owner"})
        elif changed in {"logical_call_id", "purpose", "configuration"}:
            name = "model_config_fingerprint" if changed == "configuration" else changed
            candidate.calls[index] = call.model_copy(update={"intent": call.intent.model_copy(
                update={name: "foreign-position" if changed != "purpose" else "summary"})})
        elif changed == "selected":
            candidate.calls[index] = call.model_copy(update={"settled_response_id": "0" * 64})
        elif changed == "extra_call":
            candidate.calls.append(call.model_copy(update={"intent": call.intent.model_copy(
                update={"attempt_id": "another-physical-attempt"})}))
        elif changed == "prefix":
            previous.calls[0] = previous.calls[0].model_copy(update={"phase": "unknown"})
        else:
            task = native.snapshot.tasks[0]
            updates = {"task_result": {"result": {"messages": []}}, "task_error": {"error": "captured failure"},
                "task_id": {"id": "foreign-task"}, "task_child": {"state": {}}}[changed]
            native = replace(native, snapshot=native.snapshot._replace(tasks=(task._replace(**updates),)))
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            require_settled_pending_model_call(original.source.binding, original.source, native, previous, candidate)


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_ordinary_recovery_finalizes_an_advanced_native_checkpoint_without_replay(
    ordinary_pending_message, root_budget_provider,
):
    import json

    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_message_result_reader import read_completed_message
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_task_control import wait_gate

    h = ordinary_pending_message
    transport, (url, requests) = root_budget_provider
    native_reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:advanced-recovery:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    await queue.connect()
    worker = None
    finalizer = None
    try:
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=native_reader)
        assert successor is not None
        pending_stage = h.pending_stages.get(h.owner.id, h.session_id)
        checkpoint_id = pending_stage.recoveries[-1].native_pending_proof["checkpoint_id"]
        assert await h.outbox.relay_once(queue) == 1
        worker = multiprocessing.get_context("spawn").Process(
            target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "after_native_return", None,
                "inspect_value", True, transport, url, "advanced-native-worker"),
        )
        worker.start()
        await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=worker)
        running = await h.tasks.get(successor.id)
        assert running.status == "running"
        adopted = h.pending_stages.get(h.owner.id, h.session_id)
        assert adopted.phase == "runtime_submitted" and adopted.owner_attempt_id == running.attempt_id
        assert len(requests) == 2
        worker.terminate()
        await asyncio.to_thread(worker.join, 10)
        assert worker.exitcode is not None and worker.exitcode != 0

        def checkpoint_ids():
            from psycopg import sql

            with postgres_connect(h.settings) as connection, connection.cursor() as cur:
                cur.execute(sql.SQL("SELECT checkpoint_id FROM {} WHERE thread_id=%s AND checkpoint_ns=%s "
                    "ORDER BY checkpoint_id").format(sql.Identifier(h.settings.deep_agents.checkpoint_schema,
                    "checkpoints")), (h.binding.thread_id, h.binding.checkpoint_namespace))
                return [row["checkpoint_id"] for row in cur.fetchall()]

        advanced = checkpoint_ids()
        assert checkpoint_id in advanced and advanced[-1] != checkpoint_id
        budget = await h.calls.snapshot(h.binding)
        assert len(budget.calls) == 2 and all(call.phase == "completed" for call in budget.calls)
        jobs = await h.jobs.list_jobs(h.session_id)
        events = await h.store.list_events(h.session_id)
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            cur.execute(
                f"UPDATE {h.settings.database.postgres_session_table} "
                "SET metadata=jsonb_set(metadata,'{turn_lease_expires_at}',to_jsonb(%s::text)) WHERE id=%s "
                "AND metadata->>'turn_lease_token'=%s",
                ("2000-01-01T00:00:00+00:00", h.session_id, running.lease_token),
            )
            assert cur.rowcount == 1
        terminal = await h.tasks.claim(successor.id, worker_id="advanced-native-observer", expected_binding=h.binding)
        assert terminal.status == "recovery_required" and terminal.attempt_no == 1
        original = await read_completed_message(h.tasks, h.binding, successor.id, native_reader=native_reader)
        assert original.source.task_id == successor.id and original.source.attempt_id == running.attempt_id
        assert original.native_read.proof.checkpoint_id == advanced[-1]
        oracle = json.loads(await h.redis.get(f"{h.prefix}:terminal-message-oracle"))
        assert original.runtime_result.state["framework_messages"] == oracle
        replacement = await h.tasks.ensure_framework_message_recovery(successor.id, native_reader=native_reader)
        assert replacement is not None and replacement.parent_task_id == successor.id
        sealed = h.pending_stages.get(h.owner.id, h.session_id)
        assert sealed.recoveries[-1].resume_phase == "finalizing"
        assert await h.tasks.claim(successor.id, worker_id="late-duplicate", expected_binding=h.binding) == terminal
        assert not any(event.type == "turn.completed" and event.payload.get("turn_id") == h.binding.turn_id
            for event in events)
        # The killed process also holds the single agent slot in this fixture.
        from tests.test_framework_partial_projection_recovery import reap_dead_worker_resources

        await reap_dead_worker_resources(h)
        assert await h.outbox.relay_once(queue) == 1
        finalizer = multiprocessing.get_context("spawn").Process(
            target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none", "finalizing",
                "inspect_value", True, transport, url, "advanced-native-finalizer"),
        )
        finalizer.start()
        await asyncio.to_thread(finalizer.join, 90)
        assert finalizer.exitcode == 0
        completed = await h.tasks.get(replacement.id)
        assert completed.status == "completed" and completed.result_status == "completed"
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.graph_state["framework_messages"] == oracle
        assert await h.calls.snapshot(h.binding) == budget
        assert await h.jobs.list_jobs(h.session_id) == jobs
        assert checkpoint_ids() == advanced
        assert len(requests) == 2 and h.effects == h.pending_original_effects
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert len([event for event in await h.store.list_events(h.session_id)
            if event.type == "turn.completed" and event.payload.get("turn_id") == h.binding.turn_id]) == 1
    finally:
        for process in (worker, finalizer):
            if process is not None:
                if process.is_alive():
                    process.terminate()
                await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["inline_artifact"], indirect=True)
async def test_pending_recovery_claim_rejects_artifact_content_drift_after_admission(ordinary_pending_message):
    h = ordinary_pending_message
    original_task = await h.tasks.get(h.owner.id)
    candidate = await read_pending_message(h.tasks, h.binding, h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    source_job = next(job for job in candidate.tool_jobs if job.input_payload.get('value') == 'A')
    artifacts = await h.jobs.list_artifacts(tool_job_id=source_job.id)
    assert len(artifacts) == 1
    assert artifacts[0].metadata['__storage_mode'] == 'inline_text'
    assert artifacts[0].metadata['__content_text'] == 'original attachment bytes'
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    assert successor is not None and successor.operation == 'message_recover'

    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_tool_artifact_table} "
            "SET content_text=%s WHERE id=%s AND storage_mode='inline_text'",
            ('changed attachment bytes', artifacts[0].id))
        assert cur.rowcount == 1

    requests_before, effects_before = deepcopy(h.pending_requests), deepcopy(h.effects)
    rejected = await h.tasks.claim(successor.id, worker_id='artifact-drift', expected_binding=h.binding)
    assert rejected.status == 'recovery_required'
    assert rejected.attempt_no == 0
    assert await h.tasks.get(h.owner.id) == original_task
    assert h.pending_requests == requests_before and h.effects == effects_before
    current = await h.jobs.list_artifacts(tool_job_id=source_job.id)
    assert current[0].metadata['__content_text'] == 'changed attachment bytes'


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["rustfs_artifact"], indirect=True)
async def test_pending_recovery_claim_rejects_rustfs_byte_drift_after_admission(ordinary_pending_message, monkeypatch):
    h = ordinary_pending_message
    from src.application.artifacts import artifact_storage_service

    storage_type = artifact_storage_service.ArtifactStorageService

    def fixture_storage(settings):
        storage = storage_type(settings)
        storage._rustfs_client = lambda: h.pending_rustfs_client
        return storage

    monkeypatch.setattr(artifact_storage_service, "ArtifactStorageService", fixture_storage)
    original_task = await h.tasks.get(h.owner.id)
    source_job = next(job for job in await h.jobs.list_jobs(h.session_id)
        if job.turn_id == h.binding.turn_id and job.input_payload.get('value') == 'A')
    descriptor = source_job.output_payload['artifacts'][0]
    object_key = next(key for key in h.pending_rustfs_client.objects if key[1] == descriptor['object_name'])
    original_bytes, content_type = h.pending_rustfs_client.objects[object_key]
    assert original_bytes == b'original attachment bytes'

    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    assert successor is not None and successor.operation == 'message_recover'
    assert descriptor['sha256'] == hashlib.sha256(original_bytes).hexdigest()

    h.pending_rustfs_client.objects[object_key] = (b'changed after admission', content_type)
    requests_before, effects_before = deepcopy(h.pending_requests), deepcopy(h.effects)
    rejected = await h.tasks.claim(successor.id, worker_id='rustfs-artifact-drift', expected_binding=h.binding)

    assert rejected.status == 'recovery_required'
    assert rejected.attempt_no == 0
    assert await h.tasks.get(h.owner.id) == original_task
    assert h.pending_requests == requests_before and h.effects == effects_before
    assert h.pending_rustfs_client.objects[object_key][0] == b'changed after admission'


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["inline_artifact"], indirect=True)
@pytest.mark.parametrize("drift", ["content", "label", "metadata"])
async def test_pending_recovery_admission_rejects_artifact_drift_before_successor(ordinary_pending_message, drift):
    h = ordinary_pending_message
    source_job = next(job for job in await h.jobs.list_jobs(h.session_id)
        if job.turn_id == h.binding.turn_id and job.input_payload.get('value') == 'A')
    assert source_job.output_payload['artifacts'][0]['content'] == 'original attachment bytes'
    artifacts = await h.jobs.list_artifacts(tool_job_id=source_job.id)
    assert len(artifacts) == 1
    assert artifacts[0].metadata['__content_text'] == 'original attachment bytes'
    assert artifacts[0].metadata['source_tag'] == 'pending-fixture'

    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        if drift == 'content':
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_artifact_table} "
                "SET content_text=%s WHERE id=%s AND storage_mode='inline_text'",
                ('changed before admission', artifacts[0].id))
        elif drift == 'label':
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_artifact_table} SET label=%s WHERE id=%s",
                ('changed label', artifacts[0].id))
        else:
            cur.execute(f"UPDATE {h.settings.database.postgres_tool_artifact_table} "
                "SET metadata=jsonb_set(metadata, '{source_tag}', to_jsonb(%s::text), true) WHERE id=%s",
                ('changed metadata', artifacts[0].id))
        assert cur.rowcount == 1

    effects_before, requests_before = deepcopy(h.effects), deepcopy(h.pending_requests)
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    assert successor is None
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.operation == 'message_recover']
    assert await h.tasks.get(h.owner.id) == h.expired
    assert h.effects == effects_before and h.pending_requests == requests_before
    current = await h.jobs.list_artifacts(tool_job_id=source_job.id)
    if drift == 'content':
        assert current[0].metadata['__content_text'] == 'changed before admission'
    elif drift == 'label':
        assert current[0].label == 'changed label'
    else:
        assert current[0].metadata['source_tag'] == 'changed metadata'


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_pending_recovery_rejects_external_object_proof_drift_during_admission(
    ordinary_pending_message, monkeypatch, caplog,
):
    from dataclasses import replace

    from src.runtime import framework_message_pending_reader

    h = ordinary_pending_message
    read_original = framework_message_pending_reader.read_pending_message
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")

    async def read_with_different_object_proof(*args, **kwargs):
        original = await read_original(*args, **kwargs)
        # Isolate the admission comparison from the separate byte verifier.
        assert original.tool_external_objects_sha256 != "0" * 64
        return replace(original, tool_external_objects_sha256="0" * 64)

    monkeypatch.setattr(framework_message_pending_reader, "read_pending_message",
        read_with_different_object_proof)
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
    assert await h.tasks.ensure_framework_message_recovery(h.owner.id, native_reader=reader) is None
    assert any(getattr(record, "reason", None) == "Ordinary pending source changed before recovery admission"
        for record in caplog.records)
    assert await h.tasks.get(h.owner.id) == h.expired
    assert h.pending_stages.get(h.owner.id, h.session_id) == stage
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.operation == "message_recover"]
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["rustfs_artifact"], indirect=True)
async def test_pending_recovery_admission_rejects_rustfs_artifact_byte_drift(ordinary_pending_message, monkeypatch):
    h = ordinary_pending_message
    from src.application.artifacts import artifact_storage_service

    storage_type = artifact_storage_service.ArtifactStorageService

    def fixture_storage(settings):
        storage = storage_type(settings)
        storage._rustfs_client = lambda: h.pending_rustfs_client
        return storage

    monkeypatch.setattr(artifact_storage_service, "ArtifactStorageService", fixture_storage)
    source_job = next(job for job in await h.jobs.list_jobs(h.session_id)
        if job.turn_id == h.binding.turn_id and job.input_payload.get('value') == 'A')
    descriptor = source_job.output_payload['artifacts'][0]
    assert descriptor['path'].startswith('rustfs://qa-agent/')
    assert 'content' not in descriptor
    artifacts = await h.jobs.list_artifacts(tool_job_id=source_job.id)
    assert len(artifacts) == 1 and artifacts[0].path == descriptor['path']
    assert h.pending_rustfs_client.objects
    object_key = next(key for key in h.pending_rustfs_client.objects if key[1] == descriptor['object_name'])
    original_bytes, content_type = h.pending_rustfs_client.objects[object_key]
    assert original_bytes == b'original attachment bytes'

    h.pending_rustfs_client.objects[object_key] = (b'changed object bytes', content_type)
    effects_before, requests_before = deepcopy(h.effects), deepcopy(h.pending_requests)
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)

    assert successor is None
    assert descriptor["sha256"] == hashlib.sha256(original_bytes).hexdigest()
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.operation == 'message_recover']
    assert await h.tasks.get(h.owner.id) == h.expired
    assert h.effects == effects_before and h.pending_requests == requests_before
    assert h.pending_rustfs_client.objects[object_key][0] == b'changed object bytes'


@pytest.mark.asyncio
@LIVE_RUSTFS
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("ordinary_pending_message", ["rustfs_live_artifact"], indirect=True)
async def test_real_rustfs_artifact_byte_drift_blocks_pending_recovery(ordinary_pending_message):
    h = ordinary_pending_message
    storage = h.runtime._tool_runtime_service._artifact_storage_service
    source_job = next(job for job in await h.jobs.list_jobs(h.session_id)
        if job.turn_id == h.binding.turn_id and job.input_payload.get('value') == 'A')
    descriptor = source_job.output_payload['artifacts'][0]
    artifact = next(iter(await h.jobs.list_artifacts(tool_job_id=source_job.id)))
    uri = descriptor['path']
    original_bytes = b'original attachment bytes'
    assert uri.startswith(f'rustfs://{h.settings.storage.rustfs_bucket}/')
    assert descriptor['sha256'] == hashlib.sha256(original_bytes).hexdigest()
    assert artifact.metadata['sha256'] == descriptor['sha256']

    try:
        stored = await storage.read_object_uri(uri)
        assert stored['content'] == original_bytes
        corrupted = await storage.store_uploaded_bytes(content=b'changed RustFS object bytes',
            filename='evidence.txt', object_prefix='', bucket_name=stored['bucket'],
            object_name=stored['object_name'], content_type=stored['content_type'])
        assert corrupted['uri'] == uri

        effects_before, requests_before = deepcopy(h.effects), deepcopy(h.pending_requests)
        successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
            native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
        assert successor is None
        assert not [task for task in await h.tasks.list_session(h.session_id) if task.operation == 'message_recover']
        assert await h.tasks.get(h.owner.id) == h.expired
        assert h.effects == effects_before and h.pending_requests == requests_before
        assert (await storage.read_object_uri(uri))['content'] == b'changed RustFS object bytes'
    finally:
        await storage.delete_object_uri(uri)
        assert await storage.read_object_uri_if_exists(uri) is None
        await storage.close()
