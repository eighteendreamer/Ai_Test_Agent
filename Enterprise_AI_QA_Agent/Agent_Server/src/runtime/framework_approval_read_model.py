"""Read durable application facts without resuming a graph or settling work.

No upstream counterpart (checked: framework approval journal/continuation,
integration plan §5, LangGraph persistence): public business progress joins
application receipts, jobs and leases; native checkpoints are not a UI API.
"""
from __future__ import annotations

import logging

from pydantic import ValidationError

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_approval_continuation import TERMINAL_JOBS
from src.runtime.framework_approval_journal import (
    FrameworkApprovalJournal, FrameworkApprovalRecoveryRequired, framework_approval_tables,
)
from src.runtime.framework_approval_observations import OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, api_task_from_tool_job
from src.runtime.framework_approval_adjudication import (
    ADJUDICATION_KEY, adjudication_from_artifact, validate_adjudicated_job,
)
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction, runtime_owner_table
from src.schemas.approval_progress import (
    FrameworkApprovalEffectObservationProgress, FrameworkApprovalProgress, FrameworkApprovalEffectAdjudicationProgress,
)
from src.schemas.controlled_case_approval_submission import ControlledCaseApprovalAdmission
from src.schemas.framework_approval import (
    FrameworkApprovalEffectObservation, FrameworkInterruptLink, approval_value_hash,
)
from src.schemas.runtime_binding import RuntimeBinding


logger = logging.getLogger(__name__)


class _ApprovalProgressRequiresRecovery(FrameworkApprovalRecoveryRequired):
    def __init__(self, reason, effect_observations):
        super().__init__(reason)
        self.effect_observations = effect_observations


class FrameworkApprovalReadModel:
    def __init__(self, settings):
        self._settings = settings

    def list_turn(self, session_id, turn_id):
        if not turn_id:
            return []
        settings = self._settings
        links, receipts = framework_approval_tables(settings)
        with postgres_connect(settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, settings)
            # Older/legacy inboxes may have no ToolJob storage at all. Do not
            # join that storage unless this Turn has native business approvals.
            cur.execute(f"SELECT id FROM {settings.database.postgres_approval_table} a "
                "WHERE session_id=%s AND metadata->>'turn_id'=%s "
                "AND metadata->>'framework_binding_id' IS NOT NULL "
                "AND COALESCE(metadata->>'approval_type','') <> 'ui_recording' "
                "AND (COALESCE(metadata->>'source','') NOT IN ('test_run_case_execution','test_run_agent_execution') "
                f"OR EXISTS (SELECT 1 FROM {settings.database.postgres_agent_task_table} original "
                "WHERE original.session_id=a.session_id AND original.turn_id=a.metadata->>'turn_id' "
                "AND original.operation='case_execute' "
                "AND original.runtime_binding->>'binding_id'=a.metadata->>'framework_binding_id')) "
                "AND COALESCE(metadata->>'proxy_child_session_id','')='' "
                "AND COALESCE(metadata->>'proxy_child_approval_id','')=''", (session_id, turn_id))
            ids = [row["id"] for row in cur.fetchall()]
            if not ids:
                return []
            # All facts used for each phase come from one statement snapshot.
            cur.execute(f"""SELECT to_jsonb(a) AS approval, l.link, statement_timestamp() AS observed_at,
                to_jsonb(r) AS receipt, to_jsonb(j) AS job, to_jsonb(t) AS task, to_jsonb(f) AS formal_task,
                observation_rows.effect_observations, adjudication_rows.effect_adjudications,
                o.runtime_binding, o.execution_state, o.task_id AS owner_task_id,
                o.attempt_id AS owner_attempt_id, o.owner_token,
                (o.expires_at > statement_timestamp()
                 AND (s.metadata->>'turn_lease_expires_at')::timestamptz > statement_timestamp()
                 AND s.metadata->>'turn_lease_token'=o.owner_token
                 AND s.metadata->>'turn_lease_turn_id'=o.turn_id) AS lease_active
                FROM {settings.database.postgres_approval_table} a
                LEFT JOIN {links} l ON l.approval_id=a.id
                LEFT JOIN {runtime_owner_table(settings)} o ON o.binding_id=l.binding_id
                LEFT JOIN {receipts} r ON r.approval_id=a.id
                LEFT JOIN {settings.database.postgres_tool_job_table} j ON j.id=l.link->>'tool_job_id'
                LEFT JOIN LATERAL (SELECT candidate.* FROM {settings.database.postgres_agent_task_table} candidate
                  WHERE candidate.session_id=a.session_id AND candidate.reference_id=a.id
                  AND candidate.operation IN ('approval_resume','approval_recover','case_approval') AND candidate.runtime_binding IS NOT NULL
                  ORDER BY candidate.sequence DESC LIMIT 1) t ON TRUE
                LEFT JOIN LATERAL (SELECT original.* FROM {settings.database.postgres_agent_task_table} original
                  WHERE original.session_id=a.session_id AND original.turn_id=o.turn_id
                  AND original.operation='case_execute' AND original.runtime_binding=o.runtime_binding
                  ORDER BY original.sequence DESC LIMIT 1) f ON TRUE
                LEFT JOIN LATERAL (
                  SELECT jsonb_agg(jsonb_build_object(
                      'artifact_id', evidence.id,
                      'tool_job_id', evidence.tool_job_id,
                      'record', evidence.metadata->%s,
                      'observer', to_jsonb(observer),
                      'origin_task', to_jsonb(origin),
                      'reconciliation_task', to_jsonb(reconciliation)
                    ) ORDER BY evidence.created_at,evidence.id) AS effect_observations
                  FROM {settings.database.postgres_tool_artifact_table} evidence
                  JOIN {settings.database.postgres_tool_job_table} observer ON observer.id=evidence.tool_job_id
                  LEFT JOIN {settings.database.postgres_agent_task_table} origin
                    ON origin.id=evidence.metadata->%s->>'origin_task_id'
                  LEFT JOIN {settings.database.postgres_agent_task_table} reconciliation
                    ON reconciliation.id=evidence.metadata->%s->>'reconciliation_task_id'
                  WHERE evidence.artifact_type=%s AND evidence.metadata->%s->>'approval_id'=a.id
                ) observation_rows ON TRUE
                LEFT JOIN LATERAL (
                  SELECT jsonb_agg(to_jsonb(evidence)) AS effect_adjudications
                  FROM {settings.database.postgres_tool_artifact_table} evidence
                  WHERE evidence.artifact_type=%s AND evidence.metadata->%s->>'approval_id'=a.id
                ) adjudication_rows ON TRUE
                JOIN {settings.database.postgres_session_table} s ON s.id=a.session_id
                WHERE a.id=ANY(%s) ORDER BY a.created_at,a.id""",
                (OBSERVATION_METADATA_KEY, OBSERVATION_METADATA_KEY, OBSERVATION_METADATA_KEY,
                 OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, ADJUDICATION_KEY, ADJUDICATION_KEY, ids))
            return [self._project(row, session_id, turn_id) for row in cur.fetchall()]

    def _project(self, row, session_id, turn_id):
        approval, job, receipt, task = (row[key] for key in ("approval", "job", "receipt", "task"))
        item = FrameworkApprovalProgress(approval_id=approval["id"], turn_id=turn_id,
            tool_key=approval["tool_key"], tool_name=approval["tool_name"], decision=approval["status"],
            phase="recovery_required", observed_at=row["observed_at"], decided_at=approval.get("resolved_at"))
        if job:
            item.tool_job_id, item.tool_status = job["id"], job["status"]
        if task:
            item.task_status = task["status"]
        if receipt:
            item.delivery_state = receipt["state"]
            item.delivered_at, item.applied_at = receipt["delivered_at"], receipt["applied_at"]
        try:
            adjudications = row.get("effect_adjudications") or []
            if job and ADJUDICATION_KEY in job["metadata"] and not adjudications:
                raise FrameworkApprovalRecoveryRequired("Terminal ToolJob lacks its original human adjudication")
            if len(adjudications) > 1:
                raise FrameworkApprovalRecoveryRequired("Approval has conflicting human adjudication records")
            if adjudications:
                record = adjudication_from_artifact(adjudications[0])
                if (record.approval_id != item.approval_id or record.session_id != session_id
                    or record.turn_id != turn_id or record.binding_id != row["runtime_binding"]["binding_id"]
                    or receipt is None or record.decision_id != receipt["decision_id"]):
                    raise FrameworkApprovalRecoveryRequired("Human adjudication differs from approval progress")
                validate_adjudicated_job(record, job)
                item.effect_adjudication = FrameworkApprovalEffectAdjudicationProgress(
                    id=record.id, effect_outcome=record.effect_outcome, adjudicated_at=record.adjudicated_at,
                    operator_credential_id=record.operator.credential_id)
            item.effect_observations = self._validate(row, session_id, turn_id)
            if item.decision == "pending":
                item.phase = "awaiting_decision"
            elif receipt["applied_at"] is not None:
                item.phase = "applied"
                outcome = receipt["proof"]["application"]["outcome"]
                item.outcome = "rejected" if outcome == "human_rejected" else outcome
            elif job["status"] in TERMINAL_JOBS:
                item.phase = "applying_result"
            elif job["status"] == "running":
                item.phase = "executing"
            else:
                item.phase = "decision_submitted"
        except (FrameworkApprovalRecoveryRequired, ValidationError) as exc:
            if isinstance(exc, _ApprovalProgressRequiresRecovery):
                item.effect_observations = exc.effect_observations
            logger.warning("framework_approval_progress_requires_recovery", extra={
                "session_id": session_id, "turn_id": turn_id, "approval_id": item.approval_id,
                "error_type": type(exc).__name__,
                "reason": str(exc) if isinstance(exc, FrameworkApprovalRecoveryRequired) else "invalid_identity_schema"})
        return item

    @staticmethod
    def _validate(row, session_id, turn_id):
        approval, job, receipt, task = (row[key] for key in ("approval", "job", "receipt", "task"))
        binding = RuntimeBinding.model_validate(row["runtime_binding"])
        link = FrameworkInterruptLink.model_validate(row["link"])
        FrameworkApprovalJournal.assert_business_link(binding, link, approval)
        if (binding.session_id != session_id or binding.turn_id != turn_id
            or link.binding_id != binding.binding_id or job is None
            or job["session_id"] != session_id or job["turn_id"] != turn_id
            or job["tool_key"] != link.tool_key or job["call_id"] != link.business_call_id
            or job["metadata"].get("framework_binding_id") != binding.binding_id
            or approval_value_hash(job["input_payload"]) != approval_value_hash(link.arguments)):
            raise FrameworkApprovalRecoveryRequired("Progress business identity changed")
        effect_observations = []
        for evidence in row.get("effect_observations") or []:
            record = FrameworkApprovalEffectObservation.model_validate(evidence.get("record"))
            observer = evidence.get("observer") or {}
            origin = evidence.get("origin_task") or {}
            reconciliation = evidence.get("reconciliation_task") or {}
            if (receipt is None or record.approval_id != approval["id"]
                or record.binding_id != binding.binding_id or record.decision_id != receipt["decision_id"]
                or record.original_tool_job_id != job["id"]
                or evidence.get("tool_job_id") != record.observer_tool_job_id
                or observer.get("id") != record.observer_tool_job_id
                or observer.get("session_id") != session_id
                or observer.get("tool_key") != link.tool_key or observer.get("status") != "completed"
                or FrameworkApprovalReadModel._time_value(observer.get("completed_at")) != record.observed_at
                or (observer.get("metadata") or {}).get("framework_binding_id") not in (None, binding.binding_id)
                or origin.get("id") != record.origin_task_id or origin.get("operation") != "approval_resume"
                or origin.get("reference_id") != approval["id"] or origin.get("session_id") != session_id
                or origin.get("turn_id") != turn_id or origin.get("runtime_binding") != binding.model_dump(mode="json")
                or reconciliation.get("id") != record.reconciliation_task_id
                or reconciliation.get("operation") != "framework_reconcile"
                or reconciliation.get("reference_id") != record.origin_task_id
                or reconciliation.get("parent_task_id") != record.origin_task_id
                or reconciliation.get("session_id") != session_id or reconciliation.get("turn_id") != turn_id
                or reconciliation.get("runtime_binding") != binding.model_dump(mode="json")
                or record.request_sha256 != approval_value_hash(observer.get("input_payload"))
                or record.output_sha256 != approval_value_hash(observer.get("output_payload"))):
                raise FrameworkApprovalRecoveryRequired("Target observation differs from its approval or ToolJob identity")
            original_request = api_task_from_tool_job(job, role="Original")
            observer_request = api_task_from_tool_job(observer, role="Observer")
            if (original_request.get("execution_mode") != "write"
                or original_request.get("method") not in {"POST", "PUT", "PATCH", "DELETE"}
                or observer_request.get("execution_mode") != "read" or observer_request.get("method") != "GET"
                or observer_request.get("path") != original_request.get("path")
                or observer_request.get("request_body") not in (None, {}, "")):
                raise FrameworkApprovalRecoveryRequired("Target observation is not a read-only GET for the original API path")
            output = observer.get("output_payload") or {}
            task_result = output.get("task_result") if isinstance(output, dict) else None
            if not isinstance(task_result, dict) or task_result.get("status") != "completed":
                raise FrameworkApprovalRecoveryRequired("Target observation lacks a completed API Runner result")
            effect_observations.append(FrameworkApprovalEffectObservationProgress(
                observer_tool_job_id=record.observer_tool_job_id,
                observation_sha256=approval_value_hash(record.model_dump(mode="json")),
                observed_at=record.observed_at,
                authoritative=False,
            ))
        if approval["status"] == "pending":
            if (receipt or task or job["status"] != "waiting_approval"
                or row["execution_state"] in {"cancelled", "failed", "interrupted", "recovery_required"}):
                raise FrameworkApprovalRecoveryRequired("Pending approval has execution facts")
            if effect_observations:
                raise FrameworkApprovalRecoveryRequired("Pending approval has an effect observation")
            return effect_observations
        expected = ({"type": "approve"} if approval["status"] == "approved" else
            {"type": "reject", "message": approval.get("decision_note") or "Human denied execution."})
        decision_id = task["input_payload"].get("decision_id") if task else None
        if task and task["operation"] == "case_approval":
            payload, origin = task["input_payload"], row.get("formal_task")
            if set(payload) != {"controlled_case_approval_admission"} or origin is None:
                raise FrameworkApprovalRecoveryRequired("Formal progress lacks its original decision source")
            proof = ControlledCaseApprovalAdmission.model_validate(payload["controlled_case_approval_admission"])
            original_payload = origin["input_payload"]
            if not isinstance(original_payload, dict) or not isinstance(original_payload.get("case_execution_input"), dict):
                raise FrameworkApprovalRecoveryRequired("Formal progress source has no frozen input object")
            original_input = original_payload["case_execution_input"]
            if (task["id"] != proof.task_id or task["parent_task_id"] != proof.origin_task_id
                or task["reference_id"] != proof.approval_id or proof.approval_id != approval["id"]
                or proof.binding_fingerprint != binding.fingerprint or origin["id"] != proof.origin_task_id
                or origin["attempt_id"] != proof.origin_attempt_id
                or proof.submission_sha256 != origin["input_hash"]
                or proof.input_sha256 != original_input.get("asset_sha256")
                or proof.run_item_execution_attempt_id != original_input.get("run_item_execution_attempt_id")
                or proof.decision != approval["status"] or proof.decision_sha256 != approval_value_hash(expected)
                or any(task[key] != origin[key] for key in ("session_id", "turn_id", "project_id", "run_id", "run_item_id"))):
                raise FrameworkApprovalRecoveryRequired("Formal progress decision differs from its retained original")
            decision_id = proof.decision_id
        if (receipt is None or receipt["decision"] != expected
            or receipt["decision_hash"] != approval_value_hash(expected) or task is None
            or decision_id != receipt["decision_id"]
            or task["runtime_binding"] != binding.model_dump(mode="json")):
            raise FrameworkApprovalRecoveryRequired("Progress lacks its frozen decision task")
        if receipt["applied_at"] is not None:
            evidence = (receipt["proof"] or {}).get("application") or {}
            if (receipt["state"] != "delivered" or receipt["delivered_at"] is None
                or job["status"] not in TERMINAL_JOBS
                or evidence.get("decision_hash") != receipt["decision_hash"]
                or evidence.get("tool_job_id") != job["id"]
                or evidence.get("tool_job_status") != job["status"]
                or evidence.get("tool_output_hash") != approval_value_hash(job["output_payload"])
                or evidence.get("outcome") not in {"human_rejected", "governance_denied", "tool_result"}):
                raise FrameworkApprovalRecoveryRequired("Applied progress differs from application evidence")
            return effect_observations
        if (task["status"] in {"failed", "cancelled", "interrupted", "recovery_required"}
            or row["execution_state"] in {"cancelled", "failed", "interrupted", "recovery_required"}
            or (task["status"] == "running" and (not row["lease_active"]
                or row["execution_state"] != "running"
                or row["owner_task_id"] != task["id"] or row["owner_attempt_id"] != task["attempt_id"]
                or row["owner_token"] != task["lease_token"]))
            or (job["status"] == "running" and task["status"] != "running")):
            raise _ApprovalProgressRequiresRecovery(
                "Progress execution authority expired or stopped", effect_observations)
        return effect_observations

    @staticmethod
    def _time_value(value):
        from datetime import datetime

        if isinstance(value, str):
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return value
