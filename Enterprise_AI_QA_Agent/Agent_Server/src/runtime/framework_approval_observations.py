"""Append non-authoritative target observations to the existing ToolArtifact journal."""
from __future__ import annotations

import json
import logging
from contextlib import ExitStack
from uuid import NAMESPACE_URL, uuid5

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_approval_journal import (
    FrameworkApprovalJournal,
    FrameworkApprovalRecoveryRequired,
    framework_approval_tables,
)
from src.schemas.framework_approval import (
    FrameworkApprovalEffectObservation,
    FrameworkInterruptLink,
    approval_value_hash,
)
from src.schemas.runtime_binding import RuntimeBinding


logger = logging.getLogger(__name__)
OBSERVATION_ARTIFACT_TYPE = "framework_approval_effect_observation"
OBSERVATION_METADATA_KEY = "framework_approval_effect_observation"


def _require(condition: bool, reason: str) -> None:
    if not condition:
        raise FrameworkApprovalRecoveryRequired(reason)


def api_task_from_tool_job(job: dict, *, role: str) -> dict:
    payload = job.get("input_payload") or {}
    task = payload.get("task") if isinstance(payload, dict) else None
    _require(isinstance(payload, dict) and payload.get("worker_action") == "execute_task"
        and isinstance(task, dict),
        f"{role} ToolJob is not an API Runner task")
    return task


class FrameworkApprovalObservationJournal:
    """Persist an explicit GET observation without changing original recovery facts."""

    def __init__(self, settings):
        self._settings = settings

    def record_for_approval(
        self,
        *,
        session_id: str,
        approval_id: str,
        observer_tool_job_id: str,
    ) -> FrameworkApprovalEffectObservation:
        """Resolve durable approval lineage, then record an operator-supplied GET ToolJob."""
        settings = self._settings
        links, _ = framework_approval_tables(settings)
        task_table = settings.database.postgres_agent_task_table
        with postgres_connect(settings) as connection, connection.cursor() as cur:
            cur.execute(f"""SELECT origin.id AS origin_task_id,
                    origin.runtime_binding, origin.input_payload,
                    link.link, reconciliation.id AS reconciliation_task_id
                FROM {settings.database.postgres_approval_table} approval
                JOIN public.{links} link
                  ON link.approval_id=approval.id
                 AND link.binding_id=approval.metadata->>'framework_binding_id'
                JOIN {task_table} origin
                  ON origin.session_id=approval.session_id
                 AND origin.turn_id=approval.metadata->>'turn_id'
                 AND origin.reference_id=approval.id
                 AND origin.operation='approval_resume'
                 AND origin.status='recovery_required'
                 AND origin.runtime_binding->>'binding_id'=approval.metadata->>'framework_binding_id'
                JOIN {task_table} reconciliation
                  ON reconciliation.session_id=origin.session_id
                 AND reconciliation.turn_id=origin.turn_id
                 AND reconciliation.reference_id=origin.id
                 AND reconciliation.parent_task_id=origin.id
                 AND reconciliation.operation='framework_reconcile'
                 AND reconciliation.status='recovery_required'
                 AND reconciliation.runtime_binding=origin.runtime_binding
                WHERE approval.id=%s AND approval.session_id=%s
                ORDER BY origin.sequence DESC, reconciliation.sequence DESC""",
                (approval_id, session_id))
            rows = cur.fetchall()
        _require(len(rows) == 1,
            "Target observation requires one original recovery-required approval lineage")
        row = rows[0]
        binding = RuntimeBinding.model_validate(row["runtime_binding"])
        link = FrameworkInterruptLink.model_validate(row["link"])
        decision_id = (row["input_payload"] or {}).get("decision_id")
        _require(isinstance(decision_id, str) and decision_id,
            "Target observation lineage lacks the original decision identity")
        return self.record_target_readback(
            binding=binding,
            approval_id=approval_id,
            decision_id=decision_id,
            origin_task_id=row["origin_task_id"],
            reconciliation_task_id=row["reconciliation_task_id"],
            original_tool_job_id=link.tool_job_id,
            observer_tool_job_id=observer_tool_job_id,
        )

    def record_target_readback(
        self,
        *,
        binding: RuntimeBinding,
        approval_id: str,
        decision_id: str,
        origin_task_id: str,
        reconciliation_task_id: str,
        original_tool_job_id: str,
        observer_tool_job_id: str,
        _cursor=None,
        _require_existing: bool = False,
    ) -> FrameworkApprovalEffectObservation:
        binding = RuntimeBinding.model_validate(binding.model_dump(mode="json"))
        settings = self._settings
        links, receipts = framework_approval_tables(settings)
        task_table = settings.database.postgres_agent_task_table
        jobs_table = settings.database.postgres_tool_job_table
        artifacts_table = settings.database.postgres_tool_artifact_table

        with ExitStack() as stack:
            cur = _cursor
            if cur is None:
                connection = stack.enter_context(postgres_connect(settings))
                cur = stack.enter_context(connection.cursor())
                # Share the Session-first lock order with owner/recovery writes.
                cur.execute(f"SELECT id FROM {settings.database.postgres_session_table} WHERE id=%s FOR UPDATE",
                    (binding.session_id,))
                _require(cur.fetchone() is not None, "Target observation Session is missing")
            cur.execute(f"SELECT * FROM {settings.database.postgres_approval_table} WHERE id=%s FOR SHARE",
                (approval_id,))
            approval = cur.fetchone()
            _require(approval is not None and approval["session_id"] == binding.session_id
                and approval["status"] == "approved",
                "Target observation requires the original approved business decision")

            cur.execute(f"SELECT link FROM public.{links} WHERE approval_id=%s AND binding_id=%s FOR SHARE",
                (approval_id, binding.binding_id))
            saved_link = cur.fetchone()
            _require(saved_link is not None, "Target observation lacks the original approval link")
            link = FrameworkInterruptLink.model_validate(saved_link["link"])
            FrameworkApprovalJournal.assert_business_link(binding, link, approval)
            _require(link.tool_job_id == original_tool_job_id,
                "Target observation does not name the ToolJob from the original approval link")

            cur.execute(f"SELECT * FROM public.{receipts} WHERE approval_id=%s FOR SHARE", (approval_id,))
            receipt = cur.fetchone()
            delivery_proof_valid = receipt is not None and (
                (receipt["state"] == "sending" and receipt["delivered_at"] is None and receipt["proof"] is None)
                or (receipt["state"] == "delivered" and receipt["delivered_at"] is not None
                    and receipt["proof"] is not None)
            )
            _require(receipt is not None and receipt["decision_id"] == decision_id
                and receipt["decision"] == {"type": "approve"}
                and receipt["decision_hash"] == approval_value_hash(receipt["decision"])
                and delivery_proof_valid and receipt["applied_at"] is None,
                "Target observation requires the original sending/delivered decision with no application receipt")

            cur.execute(f"SELECT * FROM {task_table} WHERE id=%s FOR SHARE", (origin_task_id,))
            origin = cur.fetchone()
            _require(origin is not None and origin["operation"] == "approval_resume"
                and origin["reference_id"] == approval_id and origin["session_id"] == binding.session_id
                and origin["turn_id"] == binding.turn_id and origin["runtime_binding"] == binding.model_dump(mode="json")
                and origin["status"] == "recovery_required"
                and (origin["input_payload"] or {}).get("decision_id") == decision_id,
                "Target observation differs from the original recovery-required approval task")

            cur.execute(f"SELECT * FROM {task_table} WHERE id=%s FOR SHARE", (reconciliation_task_id,))
            reconciliation = cur.fetchone()
            _require(reconciliation is not None and reconciliation["operation"] == "framework_reconcile"
                and reconciliation["reference_id"] == origin_task_id
                and reconciliation["parent_task_id"] == origin_task_id
                and reconciliation["session_id"] == binding.session_id
                and reconciliation["turn_id"] == binding.turn_id
                and reconciliation["runtime_binding"] == binding.model_dump(mode="json")
                and reconciliation["status"] == "recovery_required"
                and reconciliation["result_payload"] is None
                and (reconciliation["input_payload"] or {}).get("origin_task_id") == origin_task_id,
                "Target observation requires the original blocked reconciliation task")

            cur.execute(f"SELECT * FROM {jobs_table} WHERE id=%s FOR SHARE", (original_tool_job_id,))
            original_job = cur.fetchone()
            _require(original_job is not None and original_job["session_id"] == binding.session_id
                and original_job["turn_id"] == binding.turn_id and original_job["tool_key"] == link.tool_key
                and original_job["call_id"] == link.business_call_id
                and (original_job["metadata"] or {}).get("framework_binding_id") == binding.binding_id
                and original_job["input_payload"] == link.arguments and original_job["status"] == "running",
                "Original ToolJob is no longer the unresolved effect named by its approval")
            original_request = api_task_from_tool_job(original_job, role="Original")
            _require(original_request.get("execution_mode") == "write"
                and original_request.get("method") in {"POST", "PUT", "PATCH", "DELETE"}
                and isinstance(original_request.get("path"), str) and original_request["path"],
                "Original approval ToolJob is not a supported API write operation")

            # Locking the completed observation Job serializes duplicate append
            # attempts for the same operation and makes its output hash stable.
            cur.execute(f"SELECT * FROM {jobs_table} WHERE id=%s FOR UPDATE", (observer_tool_job_id,))
            observer = cur.fetchone()
            _require(observer is not None and observer["id"] != original_tool_job_id
                and observer["session_id"] == binding.session_id and observer["tool_key"] == link.tool_key
                and observer["status"] == "completed" and observer["completed_at"] is not None,
                "Target observation requires a separate completed ToolJob in the original Session")
            read_request = api_task_from_tool_job(observer, role="Observer")
            _require(read_request.get("execution_mode") == "read" and read_request.get("method") == "GET"
                and read_request.get("path") == original_request["path"]
                and read_request.get("request_body") in (None, {}, ""),
                "Observer ToolJob is not a body-free GET for the original API path")
            output = observer["output_payload"] or {}
            task_result = output.get("task_result") if isinstance(output, dict) else None
            _require(isinstance(task_result, dict) and task_result.get("status") == "completed",
                "Observer ToolJob has no completed API Runner response")

            observation = FrameworkApprovalEffectObservation(
                decision_delivery_state=receipt["state"],
                binding_id=binding.binding_id,
                approval_id=approval_id,
                decision_id=decision_id,
                origin_task_id=origin_task_id,
                reconciliation_task_id=reconciliation_task_id,
                original_tool_job_id=original_tool_job_id,
                observer_tool_job_id=observer_tool_job_id,
                request_sha256=approval_value_hash(observer["input_payload"]),
                output_sha256=approval_value_hash(output),
                observed_at=observer["completed_at"],
            )
            observation_payload = observation.model_dump(mode="json")
            observation_id = str(uuid5(NAMESPACE_URL,
                "framework-approval-effect-observation:" + approval_value_hash(observation_payload)))
            metadata = {OBSERVATION_METADATA_KEY: observation_payload}

            cur.execute(f"SELECT id,tool_job_id,metadata FROM {artifacts_table} WHERE artifact_type=%s "
                "AND metadata->%s->>'approval_id'=%s AND metadata->%s->>'observer_tool_job_id'=%s FOR SHARE",
                (OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, approval_id,
                 OBSERVATION_METADATA_KEY, observer_tool_job_id))
            existing = cur.fetchall()
            _require(len(existing) <= 1, "Approval has duplicate durable target observations for one ToolJob")
            if existing:
                row = existing[0]
                _require(row["id"] == observation_id and row["tool_job_id"] == observer_tool_job_id
                    and (row["metadata"] or {}).get(OBSERVATION_METADATA_KEY) == observation_payload,
                    "Target observation identity changed after it was recorded")
                logger.info("framework_approval_effect_observation_reused", extra={
                    "binding_id": binding.binding_id, "approval_id": approval_id,
                    "observer_tool_job_id": observer_tool_job_id, "authoritative": False,
                    "observation_artifact_id": observation_id,
                })
                return observation

            _require(not _require_existing, "Human adjudication requires an already recorded target observation")
            content = json.dumps(metadata, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
            cur.execute(f"""INSERT INTO {artifacts_table} (
                id,tool_job_id,session_id,turn_id,trace_id,tool_key,artifact_type,label,path,
                storage_mode,content_text,metadata,created_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,'inline_text',%s,%s::jsonb,%s)
            ON CONFLICT (id) DO NOTHING""",
                (observation_id, observer_tool_job_id, observer["session_id"], observer["turn_id"],
                 observer["trace_id"], observer["tool_key"], OBSERVATION_ARTIFACT_TYPE,
                 "外部效果只读观察关联（非权威）", "framework-approval-observation.json",
                 content, json.dumps(metadata, ensure_ascii=False, sort_keys=True), observer["completed_at"]))
            _require(cur.rowcount == 1, "Target observation artifact identity already belongs to another record")
            cur.execute(f"SELECT count(*) AS artifact_count FROM {artifacts_table} WHERE tool_job_id=%s",
                (observer_tool_job_id,))
            artifact_count = cur.fetchone()["artifact_count"]
            cur.execute(f"UPDATE {jobs_table} SET artifact_count=%s,updated_at=clock_timestamp() "
                "WHERE id=%s AND status='completed' RETURNING id", (artifact_count, observer_tool_job_id))
            _require(cur.fetchone() is not None, "Completed observer ToolJob changed while its evidence was appended")

        logger.info("framework_approval_effect_observation_recorded", extra={
            "binding_id": binding.binding_id, "approval_id": approval_id, "decision_id": decision_id,
            "original_tool_job_id": original_tool_job_id, "observer_tool_job_id": observer_tool_job_id,
            "reconciliation_task_id": reconciliation_task_id, "authoritative": False,
            "observation_artifact_id": observation_id,
        })
        return observation

    def list_for_approval(self, approval_id: str) -> list[FrameworkApprovalEffectObservation]:
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            cur.execute(f"SELECT tool_job_id,metadata FROM {self._settings.database.postgres_tool_artifact_table} "
                "WHERE artifact_type=%s AND metadata->%s->>'approval_id'=%s ORDER BY created_at,id",
                (OBSERVATION_ARTIFACT_TYPE, OBSERVATION_METADATA_KEY, approval_id))
            rows = cur.fetchall()
        observations = []
        for row in rows:
            value = (row["metadata"] or {}).get(OBSERVATION_METADATA_KEY)
            observation = FrameworkApprovalEffectObservation.model_validate(value)
            _require(row["tool_job_id"] == observation.observer_tool_job_id,
                "Target observation artifact is attached to a different observer ToolJob")
            observations.append(observation)
        return observations
