from __future__ import annotations

import hashlib
import json
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4

import pytest
from pydantic import ValidationError

from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask, RedisTaskQueue
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_model_call import FrameworkModelBudget, FrameworkModelCallRecord, FrameworkModelObject, model_evidence_prefix
from tests.test_agent_task_dispatch import harness
from tests.test_framework_model_admission import admission, model_configuration, snapshot_budget, submit
from tests.test_framework_model_calls import intent


def database_state(h):
    # Compare exact rows without printing lease tokens in assertion diagnostics.
    tables = [getattr(h.settings.database, f"postgres_{name}_table") for name in (
        "session", "message", "event", "task_outbox", "agent_task", "agent_attempt")]
    tables += [f"{h.tasks._tasks}_runtime", f"{h.tasks._tasks}_message_stage",
        h.calls.budgets_table, h.calls.calls_table, h.calls.uploads_table]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        values = {}
        for table in tables:
            cur.execute(f"SELECT * FROM {table}")
            rows = sorted(json.dumps(row, sort_keys=True, default=str) for row in cur.fetchall())
            values[table] = (len(rows), hashlib.sha256("\n".join(rows).encode()).hexdigest())
        return values


async def prepare_call(h, *, expire=True):
    submitted = await submit(h)
    h.original = await h.tasks.claim(submitted.id, worker_id="original", expected_binding=h.binding)
    h.call = await h.calls.prepare_initial(h.original.runtime_owner,
        intent(position_version=1, model_config_fingerprint=h.binding.model_config_fingerprint))
    if expire:
        assert await h.store.renew_turn_execution(h.session_id, h.original.lease_token, 0)
    return h.call


def dispatcher(h, capabilities=None):
    selected = AgentTaskDispatcher(h.settings, h.tasks, h.sessions, h.resources,
        framework_model_calls=h.calls,
        framework_capabilities=capabilities or FrameworkWorkerCapabilities("a" * 64, True))
    h.executions = []
    h.claimed_epochs = []

    async def execute(task):
        h.executions.append(task.id)
        h.claimed_epochs.append(task.runtime_owner.owner_epoch)

    selected._execute = execute
    return selected


async def deliver(h, selected):
    await selected.handle_v2(QueuedTask("format-admission", h.command.model_dump(mode="json")),
        worker_id="format-reader")


def graph_input_budget_wire():
    from src.schemas.model_config import ModelInvocationParameters

    snapshot = ModelInvocationParameters.from_configuration(model_configuration())
    return {"schema_version": 3, "max_calls": 8, "max_tokens": 500_000,
        "deadline_at": "2030-01-01T00:00:00Z", "model_config_fingerprints": {"primary": snapshot.fingerprint},
        "model_configurations": {"primary": snapshot.model_dump(mode="json")}}


def test_new_graph_input_budget_is_readable_without_changing_legacy_reservations():
    raw = graph_input_budget_wire()
    budget = FrameworkModelBudget.model_validate(raw)
    assert budget.model_dump(mode="json") == raw and budget.graph_input_reservation_version == 2
    historical_raw = {**raw, "schema_version": 2}
    historical = FrameworkModelBudget.model_validate(historical_raw)
    assert historical.model_dump(mode="json") == historical_raw and historical.graph_input_reservation_version == 1
    assert budget.root_configuration(raw["model_config_fingerprints"]["primary"]) == historical.root_configuration(
        raw["model_config_fingerprints"]["primary"])
    current = FrameworkWorkerCapabilities("a" * 64, True)
    old = replace(current, model_budget_max_version=2)
    with pytest.raises(TaskDeferred, match="framework_model_budget_format_unavailable"):
        old.require_model_ledger_format("budget", raw)
    current.require_model_ledger_format("budget", raw)
    for field in ("model_configurations", "model_config_fingerprints"):
        changed = {**raw, field: {}}
        with pytest.raises(ValidationError):
            FrameworkModelBudget.model_validate(changed)


def test_repeated_summary_format_is_explicit_without_rewriting_original_calls():
    from datetime import datetime, timezone

    proof = dict(summary_source_message_ids=["first", "second"], summary_source_sha256="a" * 64)
    direct = intent(position_version=1, purpose="summary", **proof)
    record = FrameworkModelCallRecord(schema_version=3, binding_id="fixture-binding", intent=direct,
        owner_epoch=1, owner_task_id="task", owner_attempt_id="attempt", phase="ready",
        created_at=datetime.now(timezone.utc))
    original = record.model_dump(mode="json")
    assert "summary_source_version" not in original["intent"]
    current = FrameworkWorkerCapabilities("a" * 64, True)
    current.require_model_ledger_format("call", original)
    repeated = {**original, "intent": {**original["intent"], "summary_source_version": 2}}
    current.require_model_ledger_format("call", repeated)
    assert FrameworkModelCallRecord.model_validate(repeated).model_dump(mode="json") == repeated
    assert FrameworkModelCallRecord.model_validate(original).model_dump(mode="json") == original
    for invalid in (True, False, "2", 2.0, None):
        with pytest.raises(ValidationError):
            intent(position_version=1, purpose="summary", **proof, summary_source_version=invalid)
    with pytest.raises(ValidationError):
        intent(position_version=1, purpose="summary", summary_source_version=2)
    with pytest.raises(ValidationError):
        intent(position_version=1, purpose="agent", summary_source_version=2)


@pytest.mark.asyncio
async def test_legacy_worker_defers_exact_new_graph_budget_before_claim_and_leaves_originals_unchanged(admission):
    h = admission
    snapshot_budget(h)
    wire = {**h.budget.model_dump(mode="json"), "schema_version": 3}
    budget = FrameworkModelBudget.model_validate(wire)
    task = await submit(h, budget=budget)
    original = await h.calls.snapshot(h.binding)
    assert original.policy == budget and original.calls == []
    before = database_state(h)
    selected = dispatcher(h, FrameworkWorkerCapabilities("a" * 64, True, model_budget_max_version=2))
    for _ in range(2):
        with pytest.raises(TaskDeferred, match="framework_model_budget_format_unavailable"):
            await deliver(h, selected)
        assert database_state(h) == before
        assert h.executions == h.runtime.calls == []
    assert (await h.tasks.get(task.id)).attempt_no == 0
    assert await h.calls.snapshot(h.binding) == original
    assert (await submit(h, budget=budget)).id == task.id


@pytest.mark.asyncio
@pytest.mark.parametrize("path,value", [
    (["schema_version"], 4),
    (["intent", "summary_source_version"], 3),
    (["future_field"], "private-format-diagnostic"),
    (["intent", "future_field"], "private-format-diagnostic"),
])
async def test_incompatible_model_call_is_deferred_before_replacement_claim(admission, path, value, caplog):
    h = admission
    await prepare_call(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,%s,%s::jsonb) "
            "WHERE binding_id=%s", (path, json.dumps(value), h.binding.binding_id))
    before = database_state(h)
    selected = dispatcher(h)
    with pytest.raises(TaskDeferred, match="framework_model_call_format_unavailable"):
        await deliver(h, selected)
    assert database_state(h) == before
    assert h.executions == h.runtime.calls == []
    saved = await h.tasks.get(h.command.task_id)
    assert saved.attempt_no == 1 and saved.attempt_id == h.original.attempt_id
    assert saved.worker_id == "original" and saved.status == "claimed"
    records = [row for row in caplog.records if row.message == "framework_model_reader_unavailable"]
    assert len(records) == 1 and records[0].binding_id == h.binding.binding_id
    assert records[0].worker_id == "format-reader" and records[0].task_id == h.command.task_id
    assert records[0].reason == "framework_model_call_format_unavailable"
    assert "private-format-diagnostic" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("path,value", [(["schema_version"], 4),
    (["future_field"], "private-format-diagnostic")])
async def test_incompatible_budget_cannot_consume_first_attempt(admission, path, value):
    h = admission
    await submit(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.calls.budgets_table} SET policy=jsonb_set(policy,%s,%s::jsonb) "
            "WHERE binding_id=%s", (path, json.dumps(value), h.binding.binding_id))
    before = database_state(h)
    with pytest.raises(TaskDeferred, match="framework_model_budget_format_unavailable"):
        await deliver(h, dispatcher(h))
    assert database_state(h) == before and h.executions == h.runtime.calls == []
    assert (await h.tasks.get(h.command.task_id)).attempt_no == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("path,value,expected", [
    (["model_configurations", "primary", "capabilities", "future_field"], "private-format-diagnostic", TaskDeferred),
    (["model_configurations", "primary", "temperature"], .75, ValidationError),
    (["model_configurations", "primary", "api_base_url_hash"], "invalid", ValidationError),
    (["model_configurations", "primary", "key"], "different-model", ValidationError),
])
async def test_snapshot_budget_reader_distinguishes_unknown_format_from_known_evidence_error(admission,
        path, value, expected, caplog):
    h = admission
    snapshot_budget(h)
    await submit(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.calls.budgets_table} SET policy=jsonb_set(policy,%s,%s::jsonb) "
            "WHERE binding_id=%s", (path, json.dumps(value), h.binding.binding_id))
    before = database_state(h)
    with pytest.raises(expected):
        await deliver(h, dispatcher(h))
    assert database_state(h) == before and h.executions == h.runtime.calls == []
    assert (await h.tasks.get(h.command.task_id)).attempt_no == 0
    assert "private-format-diagnostic" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("max_retries", [0, 3])
async def test_old_budget_reader_keeps_original_redis_delivery_for_v2_snapshot_reader(admission, max_retries):
    h = admission
    snapshot_budget(h)
    task = await submit(h)
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="snapshot-reader", client=h.redis)
    await queue.connect()
    assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
    caps = FrameworkWorkerCapabilities("a" * 64, True)
    old = dispatcher(h, replace(caps, model_budget_max_version=1))
    before = database_state(h)

    async def handle(item):
        await old.handle_v2(item, worker_id="old-budget-reader")

    worker = RedisTaskWorker(queue, consumer="old-budget-reader", handler=handle,
        max_retries=max_retries, block_ms=0)
    assert await worker.run_once() == 0
    pending = await queue.pending()
    assert len(pending) == 1 and pending[0]["consumer"] == "old-budget-reader"
    assert database_state(h) == before and h.executions == h.runtime.calls == []
    assert await h.redis.xlen(queue.stream) == 1 and await h.redis.xlen(f"{queue.stream}:dead_letter") == 0
    selected = dispatcher(h, caps)
    owners = []
    execute = selected._execute

    async def capture(task):
        owners.append(task)
        await execute(task)

    selected._execute = capture
    await h.redis.xclaim(queue.stream, queue.group, "snapshot-reader", 0, [pending[0]["message_id"]], justid=True)
    reclaimed = await queue.consume(consumer="snapshot-reader", stream_id="0", block_ms=0)
    assert len(reclaimed) == 1 and reclaimed[0].message_id == pending[0]["message_id"]
    assert reclaimed[0].retry_count == 0 and reclaimed[0].payload == h.command.model_dump(mode="json")
    await selected.handle_v2(reclaimed[0], worker_id="snapshot-reader")
    assert await queue.ack_owned(reclaimed[0], consumer="snapshot-reader")
    assert not await queue.pending() and h.executions == [task.id] and h.claimed_epochs == [1]
    assert (await h.calls.snapshot(h.binding)).policy == h.budget and h.runtime.calls == []
    claimed = await h.tasks.get(task.id)
    assert claimed.attempt_no == 1 and claimed.worker_id == "snapshot-reader"
    assert len(owners) == 1 and owners[0].id == claimed.id
    await h.tasks.finish(owners[0], status="cancelled", error_code="snapshot_reader_contract_probe")


@pytest.mark.asyncio
@pytest.mark.parametrize("path,value", [(["schema_version"], 2),
    (["target", "future_field"], "private-format-diagnostic")])
async def test_incompatible_upload_intent_is_not_ignored_during_admission(admission, path, value):
    h = admission
    call = await prepare_call(h, expire=False)
    # Create an actual intent with no object-store I/O before expiring owner.
    upload_id = uuid4().hex
    target = FrameworkModelObject(storage_uri=f"rustfs://{h.settings.storage.rustfs_bucket}/"
        f"{model_evidence_prefix(h.binding.binding_id, call.intent.attempt_id, upload_id)}/request.json",
        sha256=call.intent.request_sha256, size_bytes=1)
    await h.calls.prepare_evidence_upload(h.original.runtime_owner, call.intent,
        upload_id=upload_id, stage="request", target=target)
    assert await h.store.renew_turn_execution(h.session_id, h.original.lease_token, 0)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.calls.uploads_table} SET record=jsonb_set(record,%s,%s::jsonb) "
            "WHERE binding_id=%s", (path, json.dumps(value), h.binding.binding_id))
    before = database_state(h)
    with pytest.raises(TaskDeferred, match="framework_model_upload_format_unavailable"):
        await deliver(h, dispatcher(h))
    assert database_state(h) == before and h.executions == h.runtime.calls == []


@pytest.mark.asyncio
async def test_ready_transfer_requires_compatible_reader_without_changing_original_call(admission):
    h = admission
    original = await prepare_call(h)
    replacement = await h.tasks.claim(h.command.task_id, worker_id="transfer", expected_binding=h.binding)
    transferred = await h.calls.transfer_ready(replacement.runtime_owner, expected=original)
    assert transferred.schema_version == 2 and len(transferred.reservation_transfers) == 1
    assert await h.store.renew_turn_execution(h.session_id, replacement.lease_token, 0)
    before = database_state(h)
    caps = FrameworkWorkerCapabilities("a" * 64, True)
    with pytest.raises(TaskDeferred, match="framework_model_call_format_unavailable"):
        await deliver(h, dispatcher(h, replace(caps, model_call_max_version=1)))
    assert database_state(h) == before and h.executions == []
    await deliver(h, dispatcher(h, caps))
    assert h.executions == [h.command.task_id] and h.runtime.calls == []
    saved = await h.tasks.get(h.command.task_id)
    assert saved.attempt_no == 3 and h.claimed_epochs == [3]
    snapshot = await h.calls.snapshot(h.binding)
    assert snapshot.calls == [transferred] and snapshot.reserved_calls == 1
    assert snapshot.policy == h.budget and snapshot.charged_tokens == original.intent.reserved_tokens


@pytest.mark.asyncio
async def test_model_format_is_rechecked_after_waiting_for_claim_lock(admission, monkeypatch):
    h = admission
    await prepare_call(h)
    selected = dispatcher(h)
    reached, original = Event(), h.tasks._lock_session

    def lock(cur, session_id):
        reached.set()
        return original(cur, session_id)

    monkeypatch.setattr(h.tasks, "_lock_session", lock)
    pending = None
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT id FROM {h.tasks._session_table} WHERE id=%s FOR UPDATE", (h.session_id,))
            pending = asyncio.create_task(deliver(h, selected))
            assert await asyncio.to_thread(reached.wait, 5)
            with postgres_connect(h.settings) as change, change.cursor() as writer:
                writer.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{schema_version}}','4') "
                    "WHERE binding_id=%s", (h.binding.binding_id,))
            before = database_state(h)
        with pytest.raises(TaskDeferred, match="framework_model_call_format_unavailable"):
            await pending
        assert database_state(h) == before and h.executions == h.runtime.calls == []
    finally:
        if pending is not None:
            await asyncio.gather(pending, return_exceptions=True)


def call_value():
    return FrameworkModelCallRecord(binding_id="binding-format", intent=intent(position_version=1),
        owner_epoch=1, owner_task_id="task-format", owner_attempt_id="worker-attempt",
        phase="ready", created_at=datetime.now(timezone.utc)).model_dump(mode="json")


@pytest.mark.parametrize("change", ["request_mapping_version", "profile_version", "known_profile_digest"])
def test_snapshot_reader_defers_future_request_profile_protocols(change):
    from src.schemas.framework_model_call import FrameworkModelBudget
    from src.schemas.model_config import ModelInvocationParameters
    from src.schemas.model_request_options import ModelRequestProfile
    from tests.test_framework_model_admission import model_configuration

    snapshot = ModelInvocationParameters.from_configuration(model_configuration(
        request_profile=ModelRequestProfile(output_formats=["json_schema"])))
    budget = FrameworkModelBudget(schema_version=2, max_calls=8, max_tokens=1000,
        deadline_at=datetime(2030, 1, 1, tzinfo=timezone.utc), model_configurations={"primary": snapshot},
        model_config_fingerprints={"primary": snapshot.fingerprint})
    wire = budget.model_dump(mode="json")
    if change == "request_mapping_version":
        wire["model_configurations"]["primary"][change] = "model-request-v2"
    elif change == "profile_version":
        wire["model_configurations"]["primary"]["request_profile"]["version"] = 2
    else:
        wire["model_configurations"]["primary"]["request_profile"]["revision"] += 1
    expected = ValidationError if change == "known_profile_digest" else TaskDeferred
    reason = "profile differs from its hash evidence" if change == "known_profile_digest" else "framework_model_budget_format_unavailable"
    with pytest.raises(expected, match=reason):
        FrameworkWorkerCapabilities("a" * 64, True).require_model_ledger_format("budget", wire)


@pytest.mark.parametrize("version", [None, 1, 2, 3])
def test_installed_reader_accepts_legacy_defaults_and_supported_call_formats(version):
    value = call_value()
    if version is None:
        value.pop("schema_version")
    else:
        value["schema_version"] = version
    FrameworkWorkerCapabilities("a" * 64, True).require_model_ledger_format("call", value)


@pytest.mark.parametrize("version", [None, True, False, "3", 3.0, 0, -1, 4])
def test_reader_does_not_coerce_unknown_explicit_call_versions(version):
    value = call_value()
    value["schema_version"] = version
    with pytest.raises(TaskDeferred, match="framework_model_call_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_model_ledger_format("call", value)


@pytest.mark.parametrize("change", ["nested_version", "nested_field", "position_version"])
def test_nested_model_protocol_formats_are_checked(change):
    value = call_value()
    if change == "position_version":
        value["intent"]["position_version"] = 2
    else:
        value["response_observations"] = [{"schema_version": 1, "observation_id": "c" * 64,
            "response": {"storage_uri": "rustfs://fixture/response", "sha256": "d" * 64, "size_bytes": 1},
            "response_kind": "langchain_messages", "authoritative": False,
            "observed_at": value["created_at"]}]
        value["response_observations"][0]["schema_version" if change == "nested_version" else "future_field"] = 2
    with pytest.raises(TaskDeferred, match="framework_model_call_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_model_ledger_format("call", value)


def test_known_data_error_is_not_disguised_as_format_deferral():
    value = call_value()
    value["usage"] = {"input_tokens": 10, "output_tokens": 10, "total_tokens": 1}
    with pytest.raises(ValidationError, match="total usage"):
        FrameworkWorkerCapabilities("a" * 64, True).require_model_ledger_format("call", value)


@pytest.mark.asyncio
async def test_known_model_data_error_rolls_back_claim_without_compatibility_fallback(admission):
    h = admission
    await prepare_call(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.calls.calls_table} SET record=jsonb_set(record,'{{usage}}',%s::jsonb) "
            "WHERE binding_id=%s", (json.dumps({"input_tokens": 10, "output_tokens": 10, "total_tokens": 1}),
             h.binding.binding_id))
    before = database_state(h)
    with pytest.raises(ValidationError, match="total usage"):
        await deliver(h, dispatcher(h))
    assert database_state(h) == before and h.executions == h.runtime.calls == []


@pytest.mark.asyncio
async def test_terminal_budgetless_task_does_not_receive_new_allowance(admission):
    h = admission
    submitted = await h.tasks.submit_v2(h.command, h.payload, h.message, idempotency_key=h.key)
    original = await h.tasks.claim(submitted.id, worker_id="budgetless-original", expected_binding=h.binding)
    await h.tasks.finish(original, status="cancelled", error_code="test_fixture_cancelled")
    before = database_state(h)
    selected = dispatcher(h)
    await deliver(h, selected)
    assert database_state(h) == before and h.executions == h.runtime.calls == []


@pytest.mark.asyncio
async def test_incompatible_consumer_keeps_delivery_for_compatible_terminal_reader(admission):
    h = admission
    call = await prepare_call(h)
    task = await h.tasks.claim(h.command.task_id, worker_id="transfer", expected_binding=h.binding)
    transferred = await h.calls.transfer_ready(task.runtime_owner, expected=call)
    assert transferred.schema_version == 2
    await h.tasks.finish(task, status="cancelled", error_code="test_fixture_cancelled")
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="model-reader", client=h.redis)
    await queue.connect()
    assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
    before = database_state(h)
    caps = FrameworkWorkerCapabilities("a" * 64, True)
    old = dispatcher(h, replace(caps, model_call_max_version=1))

    async def old_handler(item):
        await old.handle_v2(item, worker_id="old-format-reader")

    worker = RedisTaskWorker(queue, consumer="old-format-reader", handler=old_handler, block_ms=0)
    assert await worker.run_once() == 0
    pending = await queue.pending()
    assert len(pending) == 1 and pending[0]["consumer"] == "old-format-reader"
    assert database_state(h) == before and h.executions == []
    assert await h.redis.xlen(f"{queue.stream}:dead_letter") == 0
    assert await h.redis.xlen(queue.stream) == 1
    selected = dispatcher(h, caps)
    # Transfer only this test's PEL entry, then consume that consumer's pending
    # entry. No timing assumption or production reclaim interval is changed.
    await h.redis.xclaim(queue.stream, queue.group, "compatible-format-reader", 0,
        [pending[0]["message_id"]], justid=True)
    reclaimed = await queue.consume(consumer="compatible-format-reader", stream_id="0", block_ms=0)
    assert len(reclaimed) == 1 and reclaimed[0].retry_count == 0
    assert reclaimed[0].payload == h.command.model_dump(mode="json")
    await selected.handle_v2(reclaimed[0], worker_id="compatible-format-reader")
    assert await queue.ack_owned(reclaimed[0], consumer="compatible-format-reader")
    assert not await queue.pending() and database_state(h) == before
    assert h.executions == h.runtime.calls == []
    assert await h.redis.xlen(f"{queue.stream}:dead_letter") == 0
