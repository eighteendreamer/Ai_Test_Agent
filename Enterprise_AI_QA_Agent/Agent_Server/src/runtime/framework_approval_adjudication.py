"""Personal, atomic failure settlement of an API operation whose response was lost.

No upstream counterpart (checked: approval observation/continuation/recovery,
LangGraph 1.2.12 interrupt journal, v4 §7.4/§10.2): an operator may adjudicate
the effect, but cannot manufacture the original Runner response or a test pass.
The existing reconciliation/ToolJob replay path consumes the failed result.
"""
from __future__ import annotations

import json
import logging
from uuid import NAMESPACE_URL, uuid5

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.storage_utils import ensure_utc_datetime
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.framework_approval_observations import (
    OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, _require,
)
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction, lock_owner_row
from src.runtime.postgres_tool_job_store import _job_from_row
from src.runtime.framework_tool_activity import ACTIVITY_KEY, record_tool_activity
from src.schemas.framework_approval import (
    FrameworkApprovalEffectAdjudication, FrameworkApprovalEffectAdjudicationRequest,
    FrameworkApprovalEffectObservation, approval_value_hash,
)
from src.schemas.operator_identity import OperatorPrincipal
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.tool_job import ToolJobRecord


logger = logging.getLogger(__name__)
ADJUDICATION_KEY = "framework_approval_effect_adjudication"


def settlement_output(record):
    return {"status": "failed", "request_outcome": "response_lost",
        "instruction_authority": "none", "adjudication_id": record.id,
        "effect_outcome": record.effect_outcome, "tool_response_recovered": False,
        "error": "Original API response was lost. Human reconciliation closed this operation without replay."}


def read_adjudication(cur, settings, approval_id):
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_artifact_table} "
        "WHERE artifact_type=%s AND metadata->%s->>'approval_id'=%s FOR SHARE",
        (ADJUDICATION_KEY, ADJUDICATION_KEY, approval_id))
    rows = cur.fetchall()
    _require(len(rows) <= 1, "Approval has conflicting human adjudication records")
    if not rows:
        return None
    row = rows[0]
    return adjudication_from_artifact(row)


def adjudication_from_artifact(row):
    from pydantic import ValidationError

    try:
        record = FrameworkApprovalEffectAdjudication.model_validate((row["metadata"] or {}).get(ADJUDICATION_KEY))
        content = json.loads(row["content_text"])
    except (ValueError, TypeError, ValidationError) as exc:
        raise FrameworkApprovalRecoveryRequired("Human adjudication artifact is invalid") from exc
    _require(row["id"] == record.id and row["tool_job_id"] == record.original_tool_job_id
        and row["session_id"] == record.session_id and row["turn_id"] == record.turn_id
        and content == {ADJUDICATION_KEY: record.model_dump(mode="json")},
        "Human adjudication artifact identity changed")
    return record


def require_adjudicated_reconciliation(cur, settings, row, predecessor):
    """A single explicit human settlement grants one fresh reconciliation only."""
    from src.runtime.framework_approval_recovery import _successor_task_id

    _require(predecessor is not None, "Human reconciliation predecessor is missing")
    payload = row["input_payload"]
    cur.execute(f"SELECT reference_id FROM {settings.database.postgres_agent_task_table} WHERE id=%s",
        (row["reference_id"],))
    origin = cur.fetchone()
    _require(origin is not None, "Human reconciliation origin is missing")
    record = read_adjudication(cur, settings, origin["reference_id"])
    _require(record is not None and payload.get("adjudication_id") == record.id
        and record.reconciliation_task_id == row["id"]
        and row["id"] == _successor_task_id("framework_reconcile", predecessor["id"], payload.get("origin_attempt_id"))
        and record.origin_task_id == row["reference_id"]
        and record.predecessor_task_id == predecessor["id"]
        and record.binding_id == (row["runtime_binding"] or {}).get("binding_id")
        and predecessor["operation"] == "framework_reconcile" and predecessor["status"] == "recovery_required"
        and not predecessor["interrupt_requested"] and predecessor["result_payload"] is None,
        "Reconciliation has no matching explicit human adjudication")
    require_adjudicated_job(cur, settings, record)
    return record


def require_adjudicated_job(cur, settings, record):
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE id=%s FOR SHARE",
        (record.original_tool_job_id,))
    row = cur.fetchone()
    _require(row is not None, "Human adjudication ToolJob is missing")
    return validate_adjudicated_job(record, row)


def validate_adjudicated_job(record, row):
    job = ToolJobRecord.model_validate(row)
    _require(job.id == record.original_tool_job_id and job.session_id == record.session_id
        and job.turn_id == record.turn_id
        and job.status.value == "failed"
        and ensure_utc_datetime(job.completed_at) == ensure_utc_datetime(record.adjudicated_at)
        and job.metadata.get(ADJUDICATION_KEY) == record.id
        and job.metadata.get("framework_binding_id") == record.binding_id
        and job.output_payload == settlement_output(record)
        and approval_value_hash(job.output_payload) == record.settled_output_sha256,
        "Human adjudication differs from its failed ToolJob settlement")
    return job


class FrameworkApprovalEffectAdjudicator:
    def __init__(self, tasks, observations):
        self._tasks, self._observations = tasks, observations
        self._settings = tasks._settings
        if observations._settings != self._settings:
            raise ValueError("Human adjudication requires the shared observation transaction")

    def adjudicate(self, session_id, approval_id, request, principal):
        request = FrameworkApprovalEffectAdjudicationRequest.model_validate(request)
        _require(isinstance(principal, OperatorPrincipal)
            and "framework.approvals.adjudicate" in principal.permissions,
            "Human adjudication requires a verified personal principal")
        tasks, settings = self._tasks, self._settings
        from src.runtime.framework_approval_recovery import (
            FrameworkApprovalRecovery, _successor_task_id, require_recovery_origin, require_native_recovery_scope,
        )

        with postgres_connect(settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, settings)
            session = tasks._lock_session(cur, session_id)
            # Recheck after acquiring locks; an expired credential cannot commit.
            cur.execute("SELECT clock_timestamp() AS now")
            now = cur.fetchone()["now"]
            _require(principal.expires_at is None or principal.expires_at > now,
                "Human adjudication principal expired before settlement")
            existing = read_adjudication(cur, settings, approval_id)
            if existing is not None:
                _require(existing.session_id == session_id and FrameworkApprovalEffectAdjudicationRequest.model_validate(
                    existing.model_dump(include=set(FrameworkApprovalEffectAdjudicationRequest.model_fields))) == request
                    and existing.operator.model_dump(mode="json") == principal.model_dump(mode="json"),
                    "Approval already has a different human adjudication")
                require_adjudicated_job(cur, settings, existing)
                return existing
            cur.execute(f"SELECT metadata FROM {settings.database.postgres_tool_artifact_table} "
                "WHERE session_id=%s AND artifact_type=%s AND metadata->%s->>'approval_id'=%s "
                "AND tool_job_id=%s FOR SHARE",
                (session_id, OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, approval_id, request.observer_tool_job_id))
            observations = cur.fetchall()
            _require(len(observations) == 1, "Human adjudication requires one recorded target observation")
            observation = FrameworkApprovalEffectObservation.model_validate(observations[0]["metadata"][OBSERVATION_METADATA_KEY])
            _require(approval_value_hash(observation.model_dump(mode="json")) == request.observation_sha256,
                "Human adjudication target observation changed")
            cur.execute(f"SELECT runtime_binding FROM {tasks._tasks} WHERE id=%s", (observation.origin_task_id,))
            origin = cur.fetchone()
            _require(origin is not None, "Human adjudication origin is missing")
            binding = RuntimeBinding.model_validate(origin["runtime_binding"])
            owner = lock_owner_row(cur, settings, binding)
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (observation.origin_task_id,))
            origin = cur.fetchone()
            _require(not session["lease_active"] and (owner["expires_at"] is None or owner["expires_at"] <= now),
                "Human adjudication cannot replace a live execution owner")
            require_recovery_origin(cur, tasks, session, binding, origin)
            require_native_recovery_scope(cur, settings, binding)
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (observation.reconciliation_task_id,))
            predecessor = cur.fetchone()
            _require(predecessor is not None and owner["task_id"] == predecessor["id"]
                and owner["attempt_id"] == predecessor["attempt_id"] and not predecessor["interrupt_requested"],
                "Human adjudication no longer owns the blocked reconciliation lineage")
            self._observations.record_target_readback(binding=binding, approval_id=approval_id,
                decision_id=observation.decision_id, origin_task_id=origin["id"],
                reconciliation_task_id=predecessor["id"], original_tool_job_id=observation.original_tool_job_id,
                observer_tool_job_id=request.observer_tool_job_id, _cursor=cur, _require_existing=True)
            cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE id=%s FOR UPDATE",
                (observation.original_tool_job_id,))
            before_row = cur.fetchone()
            before = _job_from_row(before_row)
            _require(before.started_at is not None and before.completed_at is None
                and not before.output_payload and "tool_output_observation" not in before.metadata,
                "Original ToolJob has returned output; use its original result settlement")
            cur.execute("SELECT clock_timestamp() AS now")
            now = cur.fetchone()["now"]
            _require(principal.expires_at is None or principal.expires_at > now,
                "Human adjudication principal expired before settlement")
            identifier = str(uuid5(NAMESPACE_URL, f"framework-effect-adjudication:{approval_id}:{origin['attempt_id']}"))
            fields = dict(request.model_dump(mode="json"), id=identifier, operator=principal,
                session_id=binding.session_id, turn_id=binding.turn_id,
                binding_id=binding.binding_id, approval_id=approval_id, decision_id=observation.decision_id,
                origin_task_id=origin["id"], predecessor_task_id=predecessor["id"],
                reconciliation_task_id=_successor_task_id("framework_reconcile", predecessor["id"], origin["attempt_id"]),
                original_tool_job_id=before.id, original_job_sha256=approval_value_hash(before.model_dump(mode="json")),
                adjudicated_at=now, settled_output_sha256="0" * 64)
            record = FrameworkApprovalEffectAdjudication(**fields)
            output = settlement_output(record)
            record = record.model_copy(update={"settled_output_sha256": approval_value_hash(output)})
            metadata = {ADJUDICATION_KEY: record.model_dump(mode="json")}
            cur.execute(f"""INSERT INTO {settings.database.postgres_tool_artifact_table}
                (id,tool_job_id,session_id,turn_id,trace_id,tool_key,artifact_type,label,path,
                 storage_mode,content_text,metadata,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'inline_text',%s,%s::jsonb,%s)""",
                (record.id, before.id, before.session_id, before.turn_id, before.trace_id, before.tool_key,
                 ADJUDICATION_KEY, "人工对账结案：原响应丢失，按失败继续", "framework-effect-adjudication.json",
                 json.dumps(metadata, ensure_ascii=False), json.dumps(metadata, ensure_ascii=False), now))
            updated_metadata = {**before.metadata, ADJUDICATION_KEY: record.id}
            updated_metadata[ACTIVITY_KEY] = record_tool_activity(before_row,
                {**before_row, "status": "failed", "metadata": updated_metadata}, observed_at=now)
            cur.execute(f"""UPDATE {settings.database.postgres_tool_job_table}
                SET status='failed',output_payload=%s::jsonb,summary=%s,error_message='original_api_response_lost',
                    metadata=metadata || %s::jsonb,completed_at=%s,updated_at=%s,
                    artifact_count=(SELECT count(*) FROM {settings.database.postgres_tool_artifact_table} WHERE tool_job_id=%s)
                WHERE id=%s AND status='running'""",
                (json.dumps(output), output["error"], json.dumps(updated_metadata), now, now, before.id, before.id))
            _require(cur.rowcount == 1, "Human adjudication original ToolJob changed")
            successor = FrameworkApprovalRecovery(tasks)._publish(cur, origin, operation="framework_reconcile",
                reference_id=origin["id"], parent_id=predecessor["id"], input_payload={
                    "origin_task_id": origin["id"], "origin_attempt_id": origin["attempt_id"],
                    "predecessor_task_id": predecessor["id"], "predecessor_attempt_id": predecessor["attempt_id"],
                    "adjudication_id": record.id})
            _require(successor.id == record.reconciliation_task_id, "Human reconciliation successor identity changed")
            tasks._event(cur, origin, "framework.effect_adjudicated", {"adjudication_id": record.id,
                "approval_id": approval_id, "tool_job_id": before.id, "effect_outcome": request.effect_outcome,
                "successor_task_id": successor.id, "operator_credential_id": principal.credential_id})
        logger.info("framework_approval_effect_adjudicated", extra={"session_id": session_id,
            "approval_id": approval_id, "binding_id": binding.binding_id, "tool_job_id": before.id,
            "operator_credential_id": principal.credential_id, "task_id": successor.id})
        return record
