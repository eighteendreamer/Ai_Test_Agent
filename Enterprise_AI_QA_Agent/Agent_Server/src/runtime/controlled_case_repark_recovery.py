"""Read the lost producer's retained progress in the original settlement transaction.

No upstream counterpart (checked: approval progress/repark, Assessment-only
settlement recovery, v4 §10.1–10.2): retained progress is a different return
outcome. Keep the same Task/outbox lineage and historical source validators;
this reader never constructs a RuntimeExecutionOwner or writes parking.
"""
from dataclasses import dataclass

from src.application.models.framework_model_budget_projection import read_model_budget_material
from src.runtime.controlled_case_approval_continuation import read_approval_worker_original
from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
from src.runtime.framework_application_projection import _require
from src.runtime.framework_task_control import settlement_stop_requested
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.schemas.controlled_case_admission import read_approval_history_checkpoint
from src.schemas.framework_approval import approval_value_hash


@dataclass(frozen=True)
class ControlledCaseReparkSource:
    locked: object
    owner: object  # RuntimeCheckpointSource: identity only, never a live owner.
    checkpoint: object
    saved: object
    batch: tuple
    model_ledger_sha256: str
    continuation: object


def read_expired_repark_source(cur, originals, saved, continuation, capabilities, *, settlement_lease=None):
    tasks, settings = originals._tasks, originals._tasks._settings
    reparks = ControlledCaseApprovalReparks(continuation)
    initial, predecessors = reparks._progress._read_history(cur, saved, capabilities)
    _require(bool(predecessors), "Controlled repark recovery requires retained progress")
    actual, asset = predecessors[-1]
    _require(actual.task == saved.task and asset.task_id == saved.task["id"]
        and asset.attempt_id == saved.task["attempt_id"],
        "Controlled repark recovery requires the last original retained producer")
    parent = initial.state_asset
    for predecessor, previous in predecessors[:-1]:
        reparks._read_receipt(cur, predecessor, previous, capabilities)
        parent = previous
    _require(asset.parent_state_sha256 == parent.asset_sha256,
        "Controlled repark recovery changed its retained predecessor")
    source = reparks._progress._source(cur, saved, asset.owner_epoch)
    task, attempt, owner = originals._lock_identity_rows(cur, source)
    originals._require_case_identity(saved.case)
    _require(task["status"] == attempt["status"] == owner["execution_state"] == "recovery_required"
        and task["error_code"] == attempt["error_code"] == "execution_owner_expired"
        and attempt["finished_at"] is not None and not task["interrupt_requested"]
        and task["result_payload"] is task["result_status"] is None,
        "Controlled repark producer is not an expired, unreturned original")
    journal = read_approval_worker_original(cur, settings, task, attempt, source.owner_epoch)
    _require(not journal.events[-1].execution_returned,
        "Controlled repark expired producer was already returned")
    saved.case.store._lock_run(cur, saved.case.item.run_id)
    run = saved.case.store._read_run(cur, saved.case.item.run_id)
    session = tasks._lock_session(cur, source.binding.session_id)
    parking_receipt = None
    from src.schemas.controlled_case_settlement_recovery import settlement_recovery_task_id

    settlement_id = settlement_recovery_task_id(source.task_id, source.attempt_id)
    cur.execute(f"SELECT status,result_status,result_payload FROM {tasks._tasks} WHERE id=%s FOR SHARE",
        (settlement_id,))
    settled = cur.fetchone()
    if (settled is not None and settled["status"] == "completed"
        and settled["result_status"] == "waiting_approval"):
        parking_receipt = reparks._read_recovery_receipt(cur, saved, asset, capabilities)
    inactive_original = (not session["lease_active"]
        and session["status"] not in {"running", "waiting_approval", "cancelled"})
    scoped_settlement = False
    if settlement_lease is not None:
        from src.schemas.controlled_case_settlement_recovery import settlement_recovery_task_id

        metadata = session["metadata"]
        scoped_settlement = (
            settlement_lease.binding == source.binding
            and settlement_lease.task_id == settlement_recovery_task_id(source.task_id, source.attempt_id)
            and session["status"] == "interrupted" and session["lease_active"]
            and (metadata.get("turn_lease_turn_id"), metadata.get("turn_lease_owner"), metadata.get("turn_lease_token"))
                == (source.binding.turn_id, settlement_lease.worker_id, settlement_lease.lease_token))
    parked_recovery = (parking_receipt is not None and not session["lease_active"]
        and session["status"] == "waiting_approval")
    run_item_active = (saved.case.item.status == saved.case.attempt.status == "running"
        and saved.case.item.result_id is None)
    run_item_parked = (parked_recovery and saved.case.item.status == saved.case.attempt.status == "waiting_approval"
        and saved.case.item.result_id is None and saved.case.item.lease_expires_at is None)
    _require(not settlement_stop_requested(cur, settings, source.binding)
        and (inactive_original or scoped_settlement or parked_recovery)
        and run.status not in {"completed", "cancelled"}
        and (run_item_active or run_item_parked),
        "Controlled repark recovery requires its inactive uncompleted original")
    batch = reparks._batch(saved, asset)
    waits = continuation._submission._waits
    waits._require_settled_tool_activity(cur, source.binding, {entry.tool_job_id for entry in batch})
    continuation._submission._require_unstarted_jobs(cur, batch)
    calls = PostgresFrameworkModelCalls(settings)
    calls.require_worker_compatibility(cur, source.binding, capabilities, require_budget=False)
    ledger = calls._snapshot(cur, source.binding)
    _require(ledger == read_model_budget_material(source.binding, asset.root_model_budget),
        "Controlled repark recovery has later model activity")
    history = read_approval_history_checkpoint(saved.case.attempt)
    return ControlledCaseReparkSource(saved.case, source, history, saved, batch,
        approval_value_hash(ledger.model_dump(mode="json")), continuation), asset
