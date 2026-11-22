"""Read retained-parking lineage without granting final settlement or execution."""
from copy import deepcopy
from dataclasses import replace
import os

import pytest

from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_approval import approval_value_hash
from src.schemas.controlled_case_settlement_recovery import settlement_recovery_task_id
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_assessment import assessment_case
from tests.test_controlled_case_settlement_recovery import recovery_case, ensure
from tests.test_controlled_case_recovery_settlement import wire
from tests.test_controlled_case_settlement_dispatch import compose, queue_for
from tests.test_controlled_case_settlement_ack import originals_digest


def admission(version):
    values = dict(schema_version=version, task_id=settlement_recovery_task_id("original-B", "original-attempt"),
        origin_task_id="original-B", origin_attempt_id="original-attempt", origin_owner_epoch=2,
        binding_fingerprint="a" * 64, run_item_execution_attempt_id="formal-attempt", input_sha256="b" * 64,
        origin_task_sha256="c" * 64, origin_attempt_sha256="d" * 64, origin_owner_sha256="e" * 64,
        run_item_sha256="f" * 64, run_item_attempt_sha256="1" * 64, admitted_at="2026-11-22T00:00:00Z")
    if version == 1:
        values.update(scope="controlled_case_settlement_admission_only",
            application_commit_sha256="2" * 64, assessment_sha256="3" * 64)
    else:
        values.update(scope="controlled_case_repark_admission_only", root_task_id="initial-formal-producer",
            root_wait_sha256="2" * 64, progress_asset_sha256="3" * 64,
            model_ledger_sha256="4" * 64, pending_batch_sha256="5" * 64)
    return {**values, "asset_sha256": approval_value_hash(values)}


@pytest.mark.parametrize("version,model", [(1, "ControlledCaseSettlementAdmission"), (2, "ControlledCaseReparkAdmission")])
def test_settlement_reader_distinguishes_original_assessment_and_retained_parking(version, model):
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    raw = admission(version)
    before = deepcopy(raw)
    value = caps.require_case_settlement_format(raw)
    assert type(value).__name__ == model and value.model_dump(mode="json") == raw and raw == before
    assert not caps.controlled_case_settlement_admission_available and not caps.controlled_case_settlement_available
    if version == 2:
        assert not hasattr(value, "assessment_sha256") and not hasattr(value, "application_commit_sha256")
        assert not hasattr(value, "runtime_owner") and not hasattr(value, "lease_token")
        assert value.progress_asset_sha256 == raw["progress_asset_sha256"]


def test_old_reader_defers_retained_parking_before_decoding_and_still_reads_assessment():
    caps = replace(FrameworkWorkerCapabilities.from_artifact(deepagents_available=True),
        controlled_case_settlement_max_version=1)
    with pytest.raises(TaskDeferred, match="framework_case_settlement_format_unavailable"):
        caps.require_case_settlement_format(admission(2))
    assert caps.require_case_settlement_format(admission(1)).scope == "controlled_case_settlement_admission_only"


@pytest.mark.parametrize("change", [
    {"schema_version": True}, {"schema_version": 3}, {"schema_version": None},
    {"future_private_field": "private-codec-input"}, {"scope": "future-private-scope"},
])
def test_unavailable_repark_formats_remain_safe_compatibility_deferrals(change):
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    raw = {**admission(2), **change}
    with pytest.raises(TaskDeferred, match="framework_case_settlement_format_unavailable") as raised:
        caps.require_case_settlement_format(raw)
    assert "private" not in str(raised.value) and raised.value.__cause__ is None


@pytest.mark.parametrize("change", [
    {"task_id": "other-successor"}, {"root_task_id": "original-B"}, {"origin_owner_epoch": 0},
    {"progress_asset_sha256": "not-a-sha"}, {"asset_sha256": "0" * 64},
    {"admitted_at": "2026-11-22T00:00:00"},
])
def test_known_repark_identity_or_material_drift_is_validation_failure(change):
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    raw = {**admission(2), **change}
    if "asset_sha256" not in change:
        raw["asset_sha256"] = approval_value_hash({k: v for k, v in raw.items() if k != "asset_sha256"})
    with pytest.raises(ValueError):
        caps.require_case_settlement_format(raw)


def test_repark_material_cannot_be_read_as_final_assessment():
    from pydantic import ValidationError
    from src.schemas.controlled_case_settlement_recovery import ControlledCaseSettlementAdmission

    with pytest.raises(ValidationError):
        ControlledCaseSettlementAdmission.model_validate(admission(2))


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1", reason="requires real isolated PostgreSQL and Redis")
async def test_new_admission_reader_does_not_claim_an_unimplemented_reference_in_real_pel(
        recovery_case, monkeypatch, caplog):
    p = recovery_case
    task = await ensure(p)
    raw = deepcopy(wire(p, task.id))
    raw["case_settlement_reference"].update(schema_version=2, scope="controlled_case_repark_reference_only")
    queue = await queue_for(p, raw)
    dispatcher, _ = compose(p)
    lookup = p.s.h.tasks.get
    original_task, before = await lookup(task.id), originals_digest(p)
    entries = await p.s.h.redis.xrange(queue.stream)
    calls = []

    def forbidden(*args, **kwargs):
        calls.append(True)
        pytest.fail("A reader-only parking reference cannot look up, claim or execute its task")

    from src.schemas.runtime_binding import RuntimeExecutionOwner
    monkeypatch.setattr(p.s.h.tasks, "get", forbidden)
    monkeypatch.setattr(p.s.h.resources, "acquire", forbidden)
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    try:
        worker = RedisTaskWorker(queue, consumer="repark-wire-reader",
            handler=lambda item: dispatcher.handle_v2(item, worker_id="repark-wire-reader"), block_ms=1, max_retries=0)
        assert await worker.run_once() == 0
        assert calls == [] and originals_digest(p) == before and await lookup(task.id) == original_task
        assert original_task.status == "queued" and original_task.attempt_no == 0
        assert await p.s.h.redis.xrange(queue.stream) == entries
        pending, = await queue.pending()
        assert pending["message_id"] == entries[0][0] and pending["consumer"] == "repark-wire-reader"
        retained, = await queue.consume(consumer="repark-wire-reader", stream_id="0", block_ms=1)
        assert retained.payload == raw and retained.retry_count == 0
        assert await p.s.h.redis.xlen(queue.stream + ":dead_letter") == 0
        record, = [row for row in caplog.records if row.message == "agent_v2_command_reader_unavailable"]
        assert record.reason == "framework_command_format_unavailable" and record.exc_info is None
    finally:
        await queue.close()
