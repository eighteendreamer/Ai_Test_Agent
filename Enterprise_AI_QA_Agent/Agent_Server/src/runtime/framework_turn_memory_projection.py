"""Durable per-request Memory execution state and physical-row receipts.

The application commit freezes an immutable plan.  This module records only
derived execution facts in the same PostgreSQL transaction as each Memory row.
It deliberately does not create a task, lease, retry permission, or outbox.
"""
from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_application_projection import (
    COMMIT_KEY,
    _hash,
    _require,
)
from src.runtime.framework_message_stages import (
    message_stage_table,
    validate_message_stage,
)
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_projection_commit import (
    FrameworkTurnMemoryEmbeddingReceipt,
    FrameworkTurnMemoryExecution,
    FrameworkTurnMemoryPlan,
    FrameworkTurnMemoryReconciliation,
    FrameworkTurnMemoryRequest,
    FrameworkTurnMemoryRowReceipt,
    TURN_MEMORY_EXECUTION_KEY,
    TURN_MEMORY_PLAN_KEY,
    turn_memory_embedding_input_sha256,
    turn_memory_embedding_operation_id,
)
from src.schemas.memory import (
    MEMORY_EMBEDDING_OPERATION_ID_KEY,
    MEMORY_EMBEDDING_OPERATION_STATUS_KEY,
)

if TYPE_CHECKING:
    from src.schemas.memory import MemoryWriteRequest
    from src.schemas.runtime_binding import RuntimeExecutionOwner


MEMORY_COLUMNS = (
    "id,scope,kind,content,summary,tags,session_id,turn_id,trace_id,source,stale,"
    "mode_key,metadata,embedding::text AS embedding,created_at,updated_at"
)
LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrameworkTurnMemoryExecutionWrite:
    owner: "RuntimeExecutionOwner"
    request_id: str
    controlled_case_native: object | None = field(default=None, repr=False, compare=False)
    controlled_case_reader: object | None = field(default=None, repr=False, compare=False)


def _save_stage(cur, settings, stage, values):
    from src.runtime.framework_projection_source import save_projection_manifest

    manifest = {**(stage.source_manifest or {}), **values}
    return save_projection_manifest(cur, settings, stage, manifest, message_version=30)


def _execution(stage, plan: FrameworkTurnMemoryPlan) -> FrameworkTurnMemoryExecution | None:
    raw = (stage.source_manifest or {}).get(TURN_MEMORY_EXECUTION_KEY)
    if raw is None:
        return None
    value = FrameworkTurnMemoryExecution.model_validate_json(json.dumps(raw, ensure_ascii=False))
    _require(
        value.effect_id == plan.effect_id
        and value.session_id == plan.session_id
        and value.turn_id == plan.turn_id
        and value.binding_fingerprint == plan.binding_fingerprint
        and value.runtime_result_asset_sha256 == plan.runtime_result_asset_sha256
        and value.source_snapshot_id == plan.source_snapshot_id
        and value.plan_asset_sha256 == plan.asset_sha256,
        "Memory execution receipt differs from its frozen plan",
    )
    by_id = {item.request_id: item for item in plan.requests}
    for receipt in value.row_receipts:
        item = by_id.get(receipt.request_id)
        _require(item is not None, "Memory execution receipt has an unknown request identity")
        _require(item.ordinal == receipt.ordinal, "Memory execution receipt ordinal differs from its plan")
    for receipt in value.embedding_receipts:
        item = by_id.get(receipt.request_id)
        _require(item is not None, "Memory embedding receipt has an unknown request identity")
        _require(item.ordinal == receipt.ordinal, "Memory embedding receipt ordinal differs from its plan")
        _require(receipt.operation_id == turn_memory_embedding_operation_id(plan.effect_id, item.request_id)
            and receipt.request_sha256 == turn_memory_embedding_input_sha256(item.request),
            "Memory embedding receipt differs from its frozen request")
    _require(
        value.state != "completed" or {item.request_id for item in value.row_receipts}
        == set(by_id),
        "Completed Memory execution is missing a row receipt",
    )
    if value.schema_version == 2 and value.state == "completed":
        _require({item.request_id for item in value.embedding_receipts} == set(by_id),
            "Completed Memory execution is missing an embedding outcome")
    return value


def _new_execution(plan: FrameworkTurnMemoryPlan, *, state: str = "running") -> FrameworkTurnMemoryExecution:
    values = {
        "schema_version": 2,
        "scope": "derived_turn_memory_execution_receipt_only",
        "effect_id": plan.effect_id,
        "session_id": plan.session_id,
        "turn_id": plan.turn_id,
        "binding_fingerprint": plan.binding_fingerprint,
        "runtime_result_asset_sha256": plan.runtime_result_asset_sha256,
        "source_snapshot_id": plan.source_snapshot_id,
        "plan_asset_sha256": plan.asset_sha256,
        "state": state,
        "row_receipts": [],
        "embedding_receipts": [],
    }
    return FrameworkTurnMemoryExecution(**values, asset_sha256=approval_value_hash(values))


def _execution_with_embedding_receipt(execution: FrameworkTurnMemoryExecution,
    receipt: FrameworkTurnMemoryEmbeddingReceipt) -> FrameworkTurnMemoryExecution:
    values = execution.model_dump(mode="python", exclude={"asset_sha256"})
    values.update(schema_version=2, embedding_receipts=[
        item.model_dump(mode="python") for item in execution.embedding_receipts if item.request_id != receipt.request_id
    ] + [receipt.model_dump(mode="python")])
    values["embedding_receipts"].sort(key=lambda item: item["ordinal"])
    json_values = execution.model_dump(mode="json", exclude={"asset_sha256"})
    json_values.update(schema_version=2, embedding_receipts=[
        item.model_dump(mode="json") for item in execution.embedding_receipts if item.request_id != receipt.request_id
    ] + [receipt.model_dump(mode="json")])
    json_values["embedding_receipts"].sort(key=lambda item: item["ordinal"])
    return FrameworkTurnMemoryExecution(**values, asset_sha256=approval_value_hash(json_values))


def _require_embedding_invocation_takeover(receipt, owner) -> None:
    _require(receipt.owner_epoch != owner.owner_epoch or receipt.attempt_id != owner.attempt_id,
        "Memory embedding operation is already invoking under the current owner")


def begin_turn_memory_embedding(owner, settings, request_id: str, *,
    controlled_case_native=None, controlled_case_reader=None):
    """Persist the stable operation before provider I/O; never reclaim invoking work."""
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        stage, plan = _lock_stage_and_plan(cur, settings, owner,
            controlled_case_native=controlled_case_native, controlled_case_reader=controlled_case_reader)
        item = _request_by_id(plan, request_id)
        execution = _execution(stage, plan)
        legacy = plan.schema_version < 2 or (execution is not None and execution.schema_version == 1)
        if execution is None:
            execution = _new_execution(plan)
        existing = next((value for value in execution.embedding_receipts
            if value.request_id == request_id), None)
        if existing is not None:
            if existing.status == "invoking":
                if existing.owner_epoch == owner.owner_epoch and existing.attempt_id == owner.attempt_id:
                    LOGGER.warning("framework_turn_memory_embedding_already_invoking", extra={
                        "session_id": plan.session_id,
                        "turn_id": plan.turn_id,
                        "request_id": item.request_id,
                        "operation_id": existing.operation_id,
                        "attempt_id": owner.attempt_id,
                        "owner_epoch": owner.owner_epoch,
                        "status": "invoking",
                    })
                _require_embedding_invocation_takeover(existing, owner)
                existing = existing.model_copy(update={
                    "status": "unknown",
                    "completed_at": datetime.now(timezone.utc),
                    "error_type": "InvocationOutcomeUnobserved",
                })
                updated = _execution_with_embedding_receipt(execution, existing)
                _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: updated.model_dump(mode="json")})
                return existing, False
            return existing, False
        now = datetime.now(timezone.utc)
        receipt = FrameworkTurnMemoryEmbeddingReceipt(
            request_id=item.request_id,
            operation_id=turn_memory_embedding_operation_id(plan.effect_id, item.request_id),
            ordinal=item.ordinal,
            owner_epoch=owner.owner_epoch,
            attempt_id=owner.attempt_id,
            request_sha256=turn_memory_embedding_input_sha256(item.request),
            status="unknown" if legacy else "invoking",
            started_at=now,
            completed_at=now if legacy else None,
            error_type="LegacyExecutionHasNoEmbeddingReceipt" if legacy else None,
        )
        updated = _execution_with_embedding_receipt(execution, receipt)
        _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: updated.model_dump(mode="json")})
        return receipt, not legacy


async def begin_turn_memory_embedding_async(owner, settings, request_id: str, *,
    controlled_case_native=None, controlled_case_reader=None):
    receipt, may_invoke = await asyncio.to_thread(begin_turn_memory_embedding, owner, settings, request_id,
        controlled_case_native=controlled_case_native, controlled_case_reader=controlled_case_reader)
    level = logging.WARNING if receipt.status == "unknown" else logging.INFO
    LOGGER.log(level, "framework_turn_memory_embedding_state_observed", extra={
            "session_id": owner.binding.session_id,
            "turn_id": owner.binding.turn_id,
            "request_id": receipt.request_id,
            "operation_id": receipt.operation_id,
            "attempt_id": receipt.attempt_id,
            "owner_epoch": receipt.owner_epoch,
            "status": receipt.status,
            "error_type": receipt.error_type or "",
        })
    return receipt, may_invoke


def record_turn_memory_embedding(owner, settings, receipt: FrameworkTurnMemoryEmbeddingReceipt, *,
    controlled_case_native=None, controlled_case_reader=None):
    """Persist the provider response before the associated Memory row write."""
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        stage, plan = _lock_stage_and_plan(cur, settings, owner,
            controlled_case_native=controlled_case_native, controlled_case_reader=controlled_case_reader)
        item = _request_by_id(plan, receipt.request_id)
        _require(receipt.ordinal == item.ordinal
            and receipt.operation_id == turn_memory_embedding_operation_id(plan.effect_id, item.request_id)
            and receipt.request_sha256 == turn_memory_embedding_input_sha256(item.request),
            "Memory embedding response differs from its frozen operation")
        current = _execution(stage, plan)
        _require(current is not None and current.schema_version == 2,
            "Memory embedding response has no current execution receipt")
        prior = next((value for value in current.embedding_receipts if value.request_id == receipt.request_id), None)
        if prior is not None and prior == receipt:
            return current
        _require(prior is not None and prior.status == "invoking",
            "Memory embedding outcome cannot replace a terminal or missing operation")
        _require(prior.owner_epoch == receipt.owner_epoch and prior.attempt_id == receipt.attempt_id,
            "Memory embedding response belongs to another execution attempt")
        updated = _execution_with_embedding_receipt(current, receipt)
        _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: updated.model_dump(mode="json")})
        return updated


async def record_turn_memory_embedding_async(owner, settings, receipt: FrameworkTurnMemoryEmbeddingReceipt, *,
    controlled_case_native=None, controlled_case_reader=None):
    return await asyncio.to_thread(record_turn_memory_embedding, owner, settings, receipt,
        controlled_case_native=controlled_case_native, controlled_case_reader=controlled_case_reader)


def _plan_from_stage(stage, owner) -> FrameworkTurnMemoryPlan:
    manifest = stage.source_manifest or {}
    _require(COMMIT_KEY in manifest, "Memory execution has no application commit")
    raw = manifest.get(TURN_MEMORY_PLAN_KEY)
    _require(raw is not None, "Memory execution has no frozen plan")
    plan = FrameworkTurnMemoryPlan.model_validate(raw)
    _require(
        plan.session_id == owner.binding.session_id
        and plan.turn_id == owner.binding.turn_id
        and plan.binding_fingerprint == owner.binding.fingerprint,
        "Memory execution plan binding differs from its owner",
    )
    return plan


def _lock_stage_and_plan(cur, settings, owner, *, controlled_case_native=None, controlled_case_reader=None):
    if owner.binding.runtime_kind == "langgraph":
        from src.runtime.framework_projection_source import lock_result_source

        source, _ = lock_result_source(cur, settings, owner, controlled_case_native=controlled_case_native,
            controlled_case_reader=controlled_case_reader)
        return source, _plan_from_stage(source, owner)
    # Post-commit Memory may run before or after the stage ACK.  The generic
    # runtime-result lock intentionally accepts only runtime_submitted; this
    # derived effect instead needs the narrower owner/stage fence for both
    # runtime_submitted and projected without reopening graph execution.
    configure_runtime_owner_transaction(cur, settings)
    assert_runtime_owner(cur, settings, owner)
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE",
        (owner.task_id,))
    task = cur.fetchone()
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE",
        (owner.binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Memory execution has no message stage")
    stage = validate_message_stage(row["record"])
    _require(task is not None and task["status"] == "running"
        and task["attempt_id"] == owner.attempt_id
        and task["runtime_binding"] == owner.binding.model_dump(mode="json")
        and stage.current_task_id == owner.task_id
        and stage.phase in {"runtime_submitted", "projected"},
        "Memory execution has no matching active execution owner")
    return stage, _plan_from_stage(stage, owner)


def _row_hash(row: dict) -> str:
    return _hash(dict(row))


def _request_by_id(plan: FrameworkTurnMemoryPlan, request_id: str) -> FrameworkTurnMemoryRequest:
    matches = [item for item in plan.requests if item.request_id == request_id]
    _require(len(matches) == 1, "Memory execution request is not part of the frozen plan")
    return matches[0]


def reconcile_turn_memory_execution(
    plan: FrameworkTurnMemoryPlan,
    execution: FrameworkTurnMemoryExecution | None,
    row_hashes: dict[str, str],
    *,
    effect_failure_observed: bool = False,
) -> FrameworkTurnMemoryReconciliation:
    """Classify durable Memory evidence without granting execution authority.

    ``row_hashes`` must contain the physical Memory rows keyed by their stable
    request-derived IDs.  A row without a matching receipt, a receipt without
    a matching row, or a changed row is drift rather than a missing request.
    Missing requests become ``unknown`` when a post-commit failure was
    observed (or when no execution receipt exists); they are ``partial`` only
    when the durable execution receipt proves a prefix of the plan.
    """
    expected = {item.request_id: item.ordinal for item in plan.requests}
    receipts = {item.request_id: item for item in (execution.row_receipts if execution else [])}
    drifted = set(row_hashes) - set(expected)
    drifted.update(set(receipts) - set(expected))
    committed: list[str] = []
    for request_id, receipt in receipts.items():
        if expected.get(request_id) != receipt.ordinal or receipt.memory_id != request_id:
            drifted.add(request_id)
            continue
        if row_hashes.get(receipt.memory_id) != receipt.row_sha256:
            drifted.add(request_id)
            continue
        committed.append(request_id)
    for row_id in set(row_hashes).intersection(expected) - set(receipts):
        drifted.add(row_id)

    committed.sort(key=lambda request_id: expected[request_id])
    missing = [request_id for request_id in expected if request_id not in receipts]
    embedding_receipts = execution.embedding_receipts if execution is not None else []
    unknown_embedding = [item.operation_id for item in embedding_receipts if item.status in {"invoking", "unknown"}]
    unavailable_embedding = [item.request_id for item in embedding_receipts if item.status == "unavailable"]
    if drifted:
        return FrameworkTurnMemoryReconciliation(
            effect_id=plan.effect_id,
            session_id=plan.session_id,
            turn_id=plan.turn_id,
            binding_fingerprint=plan.binding_fingerprint,
            runtime_result_asset_sha256=plan.runtime_result_asset_sha256,
            source_snapshot_id=plan.source_snapshot_id,
            plan_asset_sha256=plan.asset_sha256,
            status="drifted",
            request_ids=committed,
            missing_request_ids=missing,
            drifted_request_ids=sorted(drifted),
            unknown_embedding_operation_ids=unknown_embedding,
            unavailable_embedding_request_ids=unavailable_embedding,
            failure_observed=effect_failure_observed,
            reason_code="row_evidence_drifted",
        )
    if unknown_embedding:
        return FrameworkTurnMemoryReconciliation(
            effect_id=plan.effect_id,
            session_id=plan.session_id,
            turn_id=plan.turn_id,
            binding_fingerprint=plan.binding_fingerprint,
            runtime_result_asset_sha256=plan.runtime_result_asset_sha256,
            source_snapshot_id=plan.source_snapshot_id,
            plan_asset_sha256=plan.asset_sha256,
            status="unknown",
            request_ids=committed,
            missing_request_ids=missing,
            unknown_request_ids=[item.request_id for item in embedding_receipts
                if item.status in {"invoking", "unknown"}],
            unknown_embedding_operation_ids=unknown_embedding,
            unavailable_embedding_request_ids=unavailable_embedding,
            failure_observed=effect_failure_observed,
            reason_code="embedding_effect_unknown",
        )
    if not missing:
        if execution is None or execution.state != "completed":
            return FrameworkTurnMemoryReconciliation(
                effect_id=plan.effect_id,
                session_id=plan.session_id,
                turn_id=plan.turn_id,
                binding_fingerprint=plan.binding_fingerprint,
                runtime_result_asset_sha256=plan.runtime_result_asset_sha256,
                source_snapshot_id=plan.source_snapshot_id,
                plan_asset_sha256=plan.asset_sha256,
                status="drifted",
                request_ids=committed,
                failure_observed=effect_failure_observed,
                reason_code="execution_state_inconsistent",
                drifted_request_ids=committed,
                unavailable_embedding_request_ids=unavailable_embedding,
            )
        return FrameworkTurnMemoryReconciliation(
            effect_id=plan.effect_id,
            session_id=plan.session_id,
            turn_id=plan.turn_id,
            binding_fingerprint=plan.binding_fingerprint,
            runtime_result_asset_sha256=plan.runtime_result_asset_sha256,
            source_snapshot_id=plan.source_snapshot_id,
            plan_asset_sha256=plan.asset_sha256,
            status="completed",
            request_ids=committed,
            unavailable_embedding_request_ids=unavailable_embedding,
            failure_observed=effect_failure_observed,
            reason_code=("embedding_configuration_unavailable" if unavailable_embedding
                         else "all_rows_verified"),
        )
    unknown = missing if effect_failure_observed or execution is None else []
    return FrameworkTurnMemoryReconciliation(
        effect_id=plan.effect_id,
        session_id=plan.session_id,
        turn_id=plan.turn_id,
        binding_fingerprint=plan.binding_fingerprint,
        runtime_result_asset_sha256=plan.runtime_result_asset_sha256,
        source_snapshot_id=plan.source_snapshot_id,
        plan_asset_sha256=plan.asset_sha256,
        status="unknown" if unknown else "partial",
        request_ids=committed,
        missing_request_ids=missing,
        unknown_request_ids=unknown,
        unavailable_embedding_request_ids=unavailable_embedding,
        failure_observed=effect_failure_observed,
        reason_code=("effect_failure_observed" if effect_failure_observed
                      else "missing_execution_receipt" if execution is None
                      else "partial_rows_verified"),
    )


def read_turn_memory_reconciliation(owner, settings) -> FrameworkTurnMemoryReconciliation:
    """Read Memory effect evidence after the execution owner may be gone.

    This path verifies the immutable binding and attempt identity but does not
    require a live lease, running task, or worker token.  It is intentionally
    read-only: the returned status cannot claim a retry or compensation right.
    """
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id,status,attempt_id,runtime_binding FROM {settings.database.postgres_agent_task_table} "
            "WHERE id=%s",
            (owner.task_id,),
        )
        task = cur.fetchone()
        _require(task is not None, "Memory reconciliation task is missing")
        _require(
            task["attempt_id"] == owner.attempt_id
            and task["runtime_binding"] == owner.binding.model_dump(mode="json"),
            "Memory reconciliation task identity differs from its binding",
        )
        cur.execute(
            f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s",
            (owner.binding.binding_id,),
        )
        saved = cur.fetchone()
        _require(saved is not None, "Memory reconciliation stage is missing")
        stage = validate_message_stage(saved["record"])
        _require(stage.phase in {"runtime_submitted", "projected"},
                 "Memory reconciliation has no post-commit stage")
        return read_source_memory_reconciliation(cur, settings, stage, owner)


def read_source_memory_reconciliation(cur, settings, source, identity) -> FrameworkTurnMemoryReconciliation:
    """Read derived evidence after the caller validates its original source.

    Message stages and formal RunItem checkpoints share the same physical-row
    algorithm. The caller retains its source transaction/locks; this function
    neither acquires execution authority nor saves or repairs any evidence.
    """
    plan = _plan_from_stage(source, identity)
    execution = _execution(source, plan)
    request_ids = [item.request_id for item in plan.requests]
    if request_ids:
        cur.execute(
            f"SELECT {MEMORY_COLUMNS} FROM {settings.database.postgres_memory_table} "
            "WHERE id=ANY(%s)",
            (request_ids,),
        )
        rows = {str(row["id"]): _row_hash(dict(row)) for row in cur.fetchall()}
    else:
        rows = {}
    cur.execute(
        f"SELECT 1 FROM {settings.database.postgres_event_table} "
        "WHERE session_id=%s AND type='session.post_commit_effect_failed' "
        "AND payload->>'effect_id'=%s AND payload->>'effect_kind'='turn_memory' "
        "AND payload->>'status'='unknown' LIMIT 1",
        (plan.session_id, plan.effect_id),
    )
    failure_observed = cur.fetchone() is not None
    result = reconcile_turn_memory_execution(
        plan, execution, rows, effect_failure_observed=failure_observed,
    )
    LOGGER.log(
        logging.WARNING if result.status in {"unknown", "drifted"} else logging.INFO,
        "framework_turn_memory_reconciliation_read",
        extra={
            "session_id": result.session_id,
            "turn_id": result.turn_id,
            "effect_id": result.effect_id,
            "status": result.status,
            "reason_code": result.reason_code,
            "request_count": len(result.request_ids),
            "missing_count": len(result.missing_request_ids),
        },
    )
    return result


async def read_turn_memory_reconciliation_async(owner, settings) -> FrameworkTurnMemoryReconciliation:
    return await asyncio.to_thread(read_turn_memory_reconciliation, owner, settings)


def prepare_memory_row_projection(cur, settings, execution: FrameworkTurnMemoryExecutionWrite,
    request: "MemoryWriteRequest", memory_id: str):
    """Validate the immutable request and lock its physical row before writing."""
    stage, plan = _lock_stage_and_plan(cur, settings, execution.owner, controlled_case_native=execution.controlled_case_native,
        controlled_case_reader=execution.controlled_case_reader)
    item = _request_by_id(plan, execution.request_id)
    normalized = request.model_copy(update={
        "turn_lease_token": None,
        "compaction_key": None,
        "compaction_owner_id": None,
    })
    receipt = _execution(stage, plan)
    operation_fields = {
        MEMORY_EMBEDDING_OPERATION_ID_KEY,
        MEMORY_EMBEDDING_OPERATION_STATUS_KEY,
    }
    embedding_fields = {
        "embedding", "embedding_model", "embedding_provider", "embedding_adapter",
        "embedding_source_dimension", "embedding_dimension", "embedding_version", "normalized",
    }
    operation_values = operation_fields.intersection(normalized.metadata)
    embedding_receipt = next((value for value in (receipt.embedding_receipts if receipt is not None else [])
        if value.request_id == item.request_id), None)
    if receipt is not None and receipt.schema_version == 2:
        _require(operation_values == operation_fields,
            "Memory row is missing its durable embedding operation identity")
    if operation_values:
        _require(operation_values == operation_fields and embedding_receipt is not None
            and normalized.metadata[MEMORY_EMBEDDING_OPERATION_ID_KEY] == embedding_receipt.operation_id
            and normalized.metadata[MEMORY_EMBEDDING_OPERATION_STATUS_KEY] == embedding_receipt.status,
            "Memory row embedding operation differs from its durable receipt")
        normalized = normalized.model_copy(update={
            "metadata": {key: value for key, value in normalized.metadata.items() if key not in operation_fields},
        })
    attached = embedding_fields.intersection(normalized.metadata)
    if attached:
        _require(embedding_receipt is not None and embedding_receipt.status == "completed",
            "Memory row contains an embedding without a completed operation receipt")
        expected = {
            "embedding": embedding_receipt.vector,
            "embedding_model": embedding_receipt.model_name,
            "embedding_provider": embedding_receipt.provider,
            "embedding_adapter": embedding_receipt.adapter,
            "embedding_source_dimension": embedding_receipt.original_dimension,
            "embedding_dimension": embedding_receipt.stored_dimension,
            "embedding_version": embedding_receipt.embedding_version,
            "normalized": embedding_receipt.normalized,
        }
        _require(all(normalized.metadata.get(key) == value for key, value in expected.items()),
            "Memory row embedding differs from its durable operation receipt")
        normalized = normalized.model_copy(update={
            "metadata": {key: value for key, value in normalized.metadata.items() if key not in embedding_fields},
        })
    _require(normalized == item.request, "Memory execution request differs from its frozen plan")
    _require(memory_id == execution.request_id, "Memory row identity is not derived from its request")
    if receipt is None:
        receipt = _new_execution(plan, state="running")
        stage = _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: receipt.model_dump(mode="json")})
    cur.execute(
        f"SELECT {MEMORY_COLUMNS} FROM {settings.database.postgres_memory_table} WHERE id=%s FOR UPDATE",
        (memory_id,),
    )
    row = cur.fetchone()
    if receipt is not None:
        prior = next((value for value in receipt.row_receipts
            if value.request_id == execution.request_id), None)
        if prior is not None:
            _require(row is not None and _row_hash(dict(row)) == prior.row_sha256,
                "Memory row differs from its original execution receipt")
        else:
            _require(row is None, "Existing Memory row has no atomic execution receipt")
    return stage, plan, receipt, (dict(row) if row is not None else None)


def record_memory_row_projection(cur, settings, execution: FrameworkTurnMemoryExecutionWrite,
    stage, plan: FrameworkTurnMemoryPlan, receipt: FrameworkTurnMemoryExecution,
    row: dict, *, memory_id: str, recorded_at: datetime | None = None):
    """Record the actual row and receipt in the same SQL transaction."""
    _require(row.get("id") == memory_id, "Memory row identity changed during write")
    existing = {item.request_id: item for item in receipt.row_receipts}
    digest = _row_hash(row)
    if execution.request_id in existing:
        _require(existing[execution.request_id].memory_id == memory_id
            and existing[execution.request_id].row_sha256 == digest,
            "Memory row differs from its original execution receipt")
        return receipt
    item = _request_by_id(plan, execution.request_id)
    recorded = recorded_at or datetime.now(timezone.utc)
    row_receipt = FrameworkTurnMemoryRowReceipt(
        request_id=execution.request_id,
        ordinal=item.ordinal,
        memory_id=memory_id,
        row_sha256=digest,
        recorded_at=recorded,
    )
    rows = [*receipt.row_receipts, row_receipt]
    rows.sort(key=lambda value: value.ordinal)
    state = "completed" if {value.request_id for value in rows} == {value.request_id for value in plan.requests} else "running"
    values = receipt.model_dump(mode="python", exclude={"asset_sha256"})
    values.update(state=state, row_receipts=[value.model_dump(mode="python") for value in rows])
    json_values = receipt.model_dump(mode="json", exclude={"asset_sha256"})
    json_values.update(state=state, row_receipts=[value.model_dump(mode="json") for value in rows])
    updated = FrameworkTurnMemoryExecution(**values, asset_sha256=approval_value_hash(json_values))
    _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: updated.model_dump(mode="json")})
    return updated


def read_turn_memory_execution(owner, settings, *, controlled_case_native=None, controlled_case_reader=None) -> FrameworkTurnMemoryExecution | None:
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        stage, plan = _lock_stage_and_plan(cur, settings, owner, controlled_case_native=controlled_case_native,
            controlled_case_reader=controlled_case_reader)
        receipt = _execution(stage, plan)
        if receipt is not None and receipt.row_receipts:
            ids = [item.memory_id for item in receipt.row_receipts]
            cur.execute(f"SELECT {MEMORY_COLUMNS} FROM {settings.database.postgres_memory_table} "
                "WHERE id=ANY(%s) FOR UPDATE", (ids,))
            rows = {row["id"]: _row_hash(dict(row)) for row in cur.fetchall()}
            _require(all(rows.get(item.memory_id) == item.row_sha256 for item in receipt.row_receipts),
                "Memory execution rows changed or disappeared")
        return receipt


async def read_turn_memory_execution_async(owner, settings, *, controlled_case_native=None, controlled_case_reader=None):
    return await asyncio.to_thread(read_turn_memory_execution, owner, settings, controlled_case_native=controlled_case_native,
        controlled_case_reader=controlled_case_reader)


def ensure_empty_turn_memory_execution(owner, settings, *, controlled_case_native=None, controlled_case_reader=None):
    """Persist a completed receipt for a valid empty requested plan."""
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        stage, plan = _lock_stage_and_plan(cur, settings, owner, controlled_case_native=controlled_case_native,
            controlled_case_reader=controlled_case_reader)
        _require(not plan.requests, "Only an empty Memory plan can be completed without rows")
        current = _execution(stage, plan)
        if current is not None:
            _require(current.state == "completed", "Empty Memory execution is not complete")
            return current
        receipt = _new_execution(plan, state="completed")
        _save_stage(cur, settings, stage, {TURN_MEMORY_EXECUTION_KEY: receipt.model_dump(mode="json")})
        return receipt
