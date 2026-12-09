from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime
from uuid import NAMESPACE_URL, uuid4, uuid5

from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_schema_lifecycle import PostgresSchemaRelation, initialize_postgres_component
from src.infrastructure.postgres_identifiers import postgres_index_name, postgres_relation_parts
from src.infrastructure.storage_utils import ensure_utc_datetime, make_json_safe
from src.schemas.tool_job import ToolArtifactRecord, ToolJobRecord, ToolJobStatus
from src.schemas.framework_native_task import child_execution_identity_from_metadata
from src.schemas.framework_tool_activity import ToolActivityEvent
from src.runtime.execution_context import current_framework_owner
from src.runtime.framework_tool_authority import (
    lock_tool_authority, execution_reference, EXECUTION_KEY, require_native_task_metadata,
)
from src.runtime.framework_tool_activity import ACTIVITY_KEY, record_tool_activity
from src.runtime.tool_output_delivery import delivery_metadata
from src.runtime.store import ContinuationLeaseLostError


logger = logging.getLogger(__name__)


class PostgresToolJobStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        postgres_relation_parts(settings.database.postgres_tool_job_table)
        postgres_relation_parts(settings.database.postgres_tool_artifact_table)
        from src.runtime.postgres_case_effect_evidence import PostgresCaseEffectEvidence
        self.effect_evidence = PostgresCaseEffectEvidence(settings)

    async def initialize(self) -> None:
        await asyncio.to_thread(
            initialize_postgres_component, self._settings, "tool_jobs",
            (
                PostgresSchemaRelation(self._settings.database.postgres_tool_job_table,
                    ("id", "session_id", "turn_id", "trace_id", "call_id", "tool_key", "tool_name",
                        "status", "attempt", "summary", "error_message", "artifact_count", "input_payload",
                        "output_payload", "metadata", "created_at", "updated_at", "heartbeat_at",
                        "started_at", "completed_at"), conflict_keys=(("id",),)),
                PostgresSchemaRelation(self._settings.database.postgres_tool_artifact_table,
                    ("id", "tool_job_id", "session_id", "turn_id", "trace_id", "tool_key", "artifact_type",
                        "label", "path", "storage_mode", "content_text", "metadata", "created_at"),
                    conflict_keys=(("id",),)),
            ), self._initialize_sync,
        )

    async def save_job(self, job: ToolJobRecord) -> ToolJobRecord:
        return await asyncio.to_thread(self._save_job_sync, job)

    async def get_job(self, job_id: str) -> ToolJobRecord | None:
        return await asyncio.to_thread(self._get_job_sync, job_id)

    async def create_job_if_absent(self, job: ToolJobRecord) -> ToolJobRecord:
        return await asyncio.to_thread(self._create_job_if_absent_sync, job)

    async def claim_job_execution(self, job_id: str) -> ToolJobRecord | None:
        return await asyncio.to_thread(self._claim_job_execution_sync, job_id)

    async def assert_framework_dispatch(self, job_id: str) -> None:
        await asyncio.to_thread(self._assert_framework_dispatch_sync, job_id)

    def _assert_framework_dispatch_sync(self, job_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            job = lock_tool_authority(cur, self._settings, job_id)
            if job is None or job["status"] != "running" or job["started_at"] is None:
                raise ContinuationLeaseLostError("Framework dispatch requires its claimed running ToolJob")
        owner = current_framework_owner()
        logger.info("framework_tool_dispatch_admitted", extra={"tool_job_id": job_id,
            "binding_id": owner.binding.binding_id if owner else None,
            "owner_epoch": owner.owner_epoch if owner else None})

    async def append_framework_late_output(self, job_id, owner, payload, observation) -> None:
        await asyncio.to_thread(self._append_framework_late_output_sync, job_id, owner, payload, observation)

    def _append_framework_late_output_sync(self, job_id, owner, payload, observation):
        # No upstream counterpart (checked: ToolArtifact inline evidence, plan
        # §6.2): stale responses are append-only observations, never Job results.
        reference = execution_reference(owner)
        content = json.dumps(make_json_safe(payload), ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = hashlib.sha256(content.encode("utf-8")).hexdigest()
        identity = json.dumps([job_id, reference, digest, observation["status"], observation.get("non_execution")], sort_keys=True)
        artifact_id = str(uuid5(NAMESPACE_URL, "framework-late-output:" + identity))
        metadata = {"authoritative": False, EXECUTION_KEY: reference, "output_hash": digest,
            "observation": observation, "schema_version": 1}
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            # This evidence-only transaction intentionally does not require an
            # active owner. It verifies the immutable *original* execution ref.
            job = self.get_job_in_transaction(cur, job_id, for_update=True)
            if (job is None or job.session_id != owner.binding.session_id or job.turn_id != owner.binding.turn_id
                or job.metadata.get("framework_binding_id") != owner.binding.binding_id
                or job.metadata.get(EXECUTION_KEY) != reference):
                raise ContinuationLeaseLostError("Late observation differs from the original ToolJob attempt")
            cur.execute(f"""INSERT INTO {self._settings.database.postgres_tool_artifact_table}
                (id,tool_job_id,session_id,turn_id,trace_id,tool_key,artifact_type,label,path,storage_mode,content_text,metadata,created_at)
                VALUES (%s,%s,%s,%s,%s,%s,'framework_late_output','迟到工具响应（待核对）',
                    'late-tool-output.json','inline_text',%s,%s::jsonb,clock_timestamp()) ON CONFLICT (id) DO NOTHING""",
                (artifact_id, job.id, job.session_id, job.turn_id, job.trace_id, job.tool_key, content,
                    json.dumps(metadata, ensure_ascii=False)))
        logger.info("framework_late_tool_output_observed", extra={"tool_job_id": job_id,
            "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch, "artifact_id": artifact_id})

    async def heartbeat_job_execution(self, job_id: str, owner_token: str | None = None) -> ToolJobRecord | None:
        return await asyncio.to_thread(self._heartbeat_job_execution_sync, job_id, owner_token)

    async def park_child_wait(self, job_id: str, *, summary: str, metadata: dict) -> ToolJobRecord | None:
        return await asyncio.to_thread(self._park_child_wait_sync, job_id, summary, metadata)

    def _park_child_wait_sync(self, job_id, summary, metadata):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            previous = lock_tool_authority(cur, self._settings, job_id)
            cur.execute(f"""UPDATE {self._settings.database.postgres_tool_job_table}
                SET status='waiting_children', summary=%s, metadata=metadata || %s::jsonb, updated_at=now()
                WHERE id=%s AND status='running' AND NOT (metadata ? 'tool_output_observation') RETURNING *""",
                (summary, json.dumps(make_json_safe(metadata), ensure_ascii=False), job_id))
            row = cur.fetchone()
            self._record_activity(cur, previous, row)
            return _job_from_row(row) if row else None

    async def claim_child_wait(self, job_id: str) -> ToolJobRecord | None:
        return await asyncio.to_thread(self._claim_child_wait_sync, job_id)

    def _claim_child_wait_sync(self, job_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            previous = lock_tool_authority(cur, self._settings, job_id)
            cur.execute(f"""UPDATE {self._settings.database.postgres_tool_job_table}
                SET status='running', heartbeat_at=now(), updated_at=now()
                WHERE id=%s AND status='waiting_children' RETURNING *""", (job_id,))
            row = cur.fetchone()
            self._record_activity(cur, previous, row)
            return _job_from_row(row) if row else None

    async def observe_job_output(self, job_id: str, *, output_payload: dict, observation: dict,
                                 metadata: dict | None = None, owner_token: str | None = None) -> ToolJobRecord | None:
        if metadata is None:
            return await asyncio.to_thread(self._observe_job_output_sync, job_id, output_payload, observation, None, owner_token)
        return await asyncio.to_thread(self._observe_job_output_sync, job_id, output_payload, observation, metadata, owner_token)

    def _observe_job_output_sync(self, job_id, output_payload, observation, metadata=None, owner_token=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            previous = lock_tool_authority(cur, self._settings, job_id)
            require_native_task_metadata(previous, metadata or {})
            cur.execute(f"""
                UPDATE {self._settings.database.postgres_tool_job_table}
                SET output_payload=%s::jsonb, metadata=metadata || %s::jsonb, updated_at=now()
                WHERE id=%s AND status='running' AND NOT (metadata ? 'tool_output_observation')
                  AND (%s::text IS NULL OR metadata->>'execution_owner_token'=%s)
                RETURNING *
            """, (json.dumps(make_json_safe(output_payload), ensure_ascii=False),
                  json.dumps({"tool_output_observation": observation, **make_json_safe(metadata or {})}, ensure_ascii=False),
                  job_id, owner_token, owner_token))
            row = cur.fetchone()
            self._record_activity(cur, previous, row, output_observed=True)
            if row is not None:
                self.effect_evidence.capture(cur, _job_from_row(row), output_payload, observation)
            return _job_from_row(row) if row else None

    async def settle_job_output(self, job_id: str, *, expected_output: dict, expected_observation: dict,
                               output_payload: dict, status: ToolJobStatus, summary: str,
                               error_message: str | None, artifact_count: int,
                               owner_token: str | None = None) -> ToolJobRecord | None:
        if status not in {ToolJobStatus.completed, ToolJobStatus.partial, ToolJobStatus.failed}:
            raise ValueError("Observed output requires a terminal tool status")
        return await asyncio.to_thread(self._settle_job_output_sync, job_id, expected_output,
            expected_observation, output_payload, status, summary, error_message, artifact_count, owner_token)

    def _settle_job_output_sync(self, job_id, expected_output, expected_observation, output_payload,
                               status, summary, error_message, artifact_count, owner_token=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            previous = lock_tool_authority(cur, self._settings, job_id)
            metadata = (delivery_metadata(_job_from_row(previous), expected_output=expected_output,
                expected_observation=expected_observation, output_payload=output_payload,
                status=status, artifact_count=artifact_count) if previous is not None else {})
            cur.execute(f"""
                UPDATE {self._settings.database.postgres_tool_job_table}
                SET output_payload=%s::jsonb, status=%s, summary=%s, error_message=%s,
                    artifact_count=%s, metadata=metadata || %s::jsonb, completed_at=now(), updated_at=now()
                WHERE id=%s AND status IN ('running','resume_requested')
                  AND (%s::text IS NULL OR metadata->>'execution_owner_token'=%s)
                  AND output_payload=%s::jsonb AND metadata->'tool_output_observation'=%s::jsonb
                RETURNING *
            """, (json.dumps(make_json_safe(output_payload), ensure_ascii=False), status.value,
                  summary, error_message, artifact_count, json.dumps(metadata, ensure_ascii=False), job_id, owner_token, owner_token,
                  json.dumps(make_json_safe(expected_output), ensure_ascii=False),
                  json.dumps(expected_observation, ensure_ascii=False)))
            row = cur.fetchone()
            self._record_activity(cur, previous, row)
            return _job_from_row(row) if row else None

    def _heartbeat_job_execution_sync(self, job_id, owner_token=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            lock_tool_authority(cur, self._settings, job_id)
            cur.execute(f"""
                UPDATE {self._settings.database.postgres_tool_job_table}
                SET heartbeat_at = now(), updated_at = now()
                WHERE id = %s AND status = 'running'
                  AND (%s::text IS NULL OR metadata->>'execution_owner_token'=%s) RETURNING *
            """, (job_id, owner_token, owner_token))
            row = cur.fetchone()
            return _job_from_row(row) if row else None

    async def finish_job_execution(self, job_id: str, *, status: ToolJobStatus, output_payload: dict,
                                   summary: str, error_message: str | None,
                                   owner_token: str | None = None) -> ToolJobRecord | None:
        if status not in {ToolJobStatus.completed, ToolJobStatus.failed, ToolJobStatus.cancelled}:
            raise ValueError("Execution settlement requires a terminal status")
        return await asyncio.to_thread(self._finish_job_execution_sync, job_id, status, output_payload, summary, error_message, owner_token)

    def _finish_job_execution_sync(self, job_id, status, output_payload, summary, error_message, owner_token=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            previous = lock_tool_authority(cur, self._settings, job_id)
            cur.execute(f"""
                UPDATE {self._settings.database.postgres_tool_job_table}
                SET status = %s, output_payload = %s::jsonb, summary = %s, error_message = %s,
                    completed_at = now(), updated_at = now()
                WHERE id = %s AND (status = 'running' OR (status = 'cancelled' AND %s = 'cancelled'))
                  AND (%s::text IS NULL OR metadata->>'execution_owner_token'=%s)
                RETURNING *
            """, (status.value, json.dumps(make_json_safe(output_payload), ensure_ascii=False),
                  summary, error_message, job_id, status.value, owner_token, owner_token))
            row = cur.fetchone()
            self._record_activity(cur, previous, row)
            return _job_from_row(row) if row else None

    def _create_job_if_absent_sync(self, job: ToolJobRecord) -> ToolJobRecord:
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            return self.create_job_if_absent_in_transaction(cur, job)

    def create_job_if_absent_in_transaction(self, cur, job: ToolJobRecord, *, framework_owner=None) -> ToolJobRecord:
        """Preserve an existing execution while sharing its caller's transaction."""
        previous = lock_tool_authority(cur, self._settings, job.id, candidate=job, owner=framework_owner, check_execution=False)
        cur.execute(f"""INSERT INTO {self._settings.database.postgres_tool_job_table} (
            id, session_id, turn_id, trace_id, call_id, tool_key, tool_name,
            status, summary, input_payload, metadata, created_at, updated_at
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s::jsonb,%s,%s)
            ON CONFLICT (id) DO NOTHING RETURNING *""",
            (job.id, job.session_id, job.turn_id, job.trace_id, job.call_id,
             job.tool_key, job.tool_name, job.status.value, job.summary,
             json.dumps(make_json_safe(job.input_payload), ensure_ascii=False),
             json.dumps(make_json_safe(job.metadata), ensure_ascii=False), job.created_at, job.updated_at))
        inserted = cur.fetchone()
        self._record_activity(cur, previous, inserted)
        cur.execute(f"SELECT * FROM {self._settings.database.postgres_tool_job_table} WHERE id=%s FOR UPDATE",
            (job.id,))
        return _job_from_row(cur.fetchone())

    def _claim_job_execution_sync(self, job_id: str) -> ToolJobRecord | None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                return self.claim_job_execution_in_transaction(cur, job_id)

    def claim_job_execution_in_transaction(self, cur, job_id, *, metadata=None):
        """Share the original claim with domain confirmation, without whole-row replacement."""
        previous = lock_tool_authority(cur, self._settings, job_id, check_execution=False)
        metadata = dict(metadata or {})
        require_native_task_metadata(previous, metadata)
        owner = current_framework_owner()
        if owner is not None:
            metadata.update(framework_binding_id=owner.binding.binding_id,
                framework_execution_owner=execution_reference(owner))
        cur.execute(f"""
            UPDATE {self._settings.database.postgres_tool_job_table}
            SET status = 'running', started_at = now(), heartbeat_at = now(), updated_at = now(),
                metadata = metadata || jsonb_build_object('execution_owner_token', %s::text)
                    || %s::jsonb
            WHERE id = %s AND started_at IS NULL AND status IN ('queued', 'waiting_approval')
            RETURNING *""", (str(uuid4()), json.dumps(make_json_safe(metadata or {}), ensure_ascii=False), job_id))
        row = cur.fetchone()
        self._record_activity(cur, previous, row)
        return _job_from_row(row) if row else None

    def record_activity_in_transaction(self, cur, previous, current):
        """Capture domain-owned status SQL after its existing owner/Job locks."""
        self._record_activity(cur, previous, current)

    def _record_activity(self, cur, previous, current, *, output_observed=False):
        """One shared journal writer for successful bound state/output mutations.

        The Job lock and captured owner are already held. Diagnostic corruption
        preserves its original evidence and logs the rejected update; it must
        not grant rights or block an otherwise legal tool state transition.
        """
        if current is None or not current["metadata"].get("framework_binding_id"):
            return
        saved = previous["metadata"].get(ACTIVITY_KEY) if previous else None
        state_changed = previous is None or previous["status"] != current["status"] or output_observed
        journal = saved
        recorded = False
        if saved is None or state_changed:
            cur.execute("SELECT clock_timestamp() AS observed_at")
            observed_at = cur.fetchone()["observed_at"]
            try:
                journal = record_tool_activity(previous, current, observed_at=observed_at,
                    output_observed=output_observed)
                recorded = True
            except ValueError as exc:
                events = saved.get("events") if isinstance(saved, dict) else None
                logger.warning("framework_tool_activity_record_rejected", extra={
                    "tool_job_id": current["id"], "binding_id": current["metadata"]["framework_binding_id"],
                    "previous_status": previous["status"] if previous else None, "status": current["status"],
                    "activity_event_count": len(events) if isinstance(events, list) else 0,
                    "activity_observed_at": observed_at.isoformat(), "activity_output_observed": output_observed,
                    "error_type": type(exc).__name__, "automatic_replay": False})
                for index, raw in enumerate(events if isinstance(events, list) else (), 1):
                    try:
                        point = ToolActivityEvent.model_validate(raw)
                    except ValueError:
                        point = None
                    # Only typed lifecycle fields reach logs. Unknown input
                    # stays unrendered; the original journal is left intact.
                    logger.warning("framework_tool_activity_original_boundary", extra={
                        "tool_job_id": current["id"], "binding_id": current["metadata"]["framework_binding_id"],
                        "activity_boundary_index": index,
                        "activity_status": point.status.value if point else "<unsupported>",
                        "activity_observed_at": point.observed_at.isoformat() if point else None,
                        "activity_output_observed": point.output_observed if point else None,
                        "automatic_replay": False})
        if journal is not None and current["metadata"].get(ACTIVITY_KEY) != journal:
            cur.execute(f"UPDATE {self._settings.database.postgres_tool_job_table} "
                "SET metadata=jsonb_set(metadata,'{framework_tool_activity}',%s::jsonb) WHERE id=%s",
                (json.dumps(journal, ensure_ascii=False), current["id"]))
            current["metadata"][ACTIVITY_KEY] = journal
        if state_changed and recorded:
            logger.info("framework_tool_activity_transition_recorded", extra={
                "tool_job_id": current["id"], "binding_id": current["metadata"]["framework_binding_id"],
                "previous_status": previous["status"] if previous else None, "status": current["status"]})

    async def list_jobs(self, session_id: str | None = None) -> list[ToolJobRecord]:
        return await asyncio.to_thread(self._list_jobs_sync, session_id)

    async def list_latest_jobs_for_sessions(self, session_ids: list[str], tool_keys: list[str]) -> list[ToolJobRecord]:
        return await asyncio.to_thread(self._list_latest_jobs_for_sessions_sync, session_ids, tool_keys)

    async def save_artifact(self, artifact: ToolArtifactRecord) -> ToolArtifactRecord:
        return await asyncio.to_thread(self._save_artifact_sync, artifact)

    async def get_artifact(self, artifact_id: str) -> ToolArtifactRecord | None:
        return await asyncio.to_thread(self._get_artifact_sync, artifact_id)

    async def list_artifacts(
        self,
        session_id: str | None = None,
        tool_job_id: str | None = None,
    ) -> list[ToolArtifactRecord]:
        return await asyncio.to_thread(self._list_artifacts_sync, session_id, tool_job_id)

    async def list_artifacts_for_sessions(
        self,
        session_ids: list[str],
    ) -> list[ToolArtifactRecord]:
        return await asyncio.to_thread(self._list_artifacts_for_sessions_sync, session_ids)

    async def mark_stale_running_jobs(self, timeout_seconds: int, *, job_ids: list[str] | None = None) -> list[ToolJobRecord]:
        return await asyncio.to_thread(self._mark_stale_running_jobs_sync, timeout_seconds, job_ids)

    def _initialize_sync(self) -> None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._settings.database.postgres_tool_job_table} (
                        id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        turn_id TEXT NOT NULL,
                        trace_id TEXT NOT NULL,
                        call_id TEXT NOT NULL,
                        tool_key TEXT NOT NULL,
                        tool_name TEXT NOT NULL,
                        status TEXT NOT NULL,
                        attempt INTEGER NOT NULL DEFAULT 1,
                        summary TEXT NOT NULL DEFAULT '',
                        error_message TEXT NULL,
                        artifact_count INTEGER NOT NULL DEFAULT 0,
                        input_payload JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        output_payload JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL,
                        heartbeat_at TIMESTAMPTZ NULL,
                        started_at TIMESTAMPTZ NULL,
                        completed_at TIMESTAMPTZ NULL
                    )
                    """
                )
                cur.execute(
                    f"""
                    CREATE TABLE IF NOT EXISTS {self._settings.database.postgres_tool_artifact_table} (
                        id TEXT PRIMARY KEY,
                        tool_job_id TEXT NOT NULL,
                        session_id TEXT NOT NULL,
                        turn_id TEXT NOT NULL,
                        trace_id TEXT NOT NULL,
                        tool_key TEXT NOT NULL,
                        artifact_type TEXT NOT NULL,
                        label TEXT NULL,
                        path TEXT NOT NULL,
                        storage_mode TEXT NOT NULL DEFAULT 'path_only',
                        content_text TEXT NOT NULL DEFAULT '',
                        metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                        created_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {postgres_index_name(self._settings.database.postgres_tool_job_table, 'session_created')} "
                    f"ON {self._settings.database.postgres_tool_job_table} (session_id, created_at DESC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {postgres_index_name(self._settings.database.postgres_tool_job_table, 'status_updated')} "
                    f"ON {self._settings.database.postgres_tool_job_table} (status, updated_at DESC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {postgres_index_name(self._settings.database.postgres_tool_artifact_table, 'job_created')} "
                    f"ON {self._settings.database.postgres_tool_artifact_table} (tool_job_id, created_at ASC)"
                )
                cur.execute(
                    f"CREATE INDEX IF NOT EXISTS {postgres_index_name(self._settings.database.postgres_tool_artifact_table, 'session_created')} "
                    f"ON {self._settings.database.postgres_tool_artifact_table} (session_id, created_at ASC)"
                )

    def _save_job_sync(self, job: ToolJobRecord) -> ToolJobRecord:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                return self.save_job_in_transaction(cur, job)

    def save_job_in_transaction(self, cur, job: ToolJobRecord, *, framework_owner=None) -> ToolJobRecord:
        """Save using the caller's transaction, without committing independently."""
        previous = lock_tool_authority(cur, self._settings, job.id, candidate=job, owner=framework_owner)
        cur.execute(
            f"""
            INSERT INTO {self._settings.database.postgres_tool_job_table} (
                id, session_id, turn_id, trace_id, call_id, tool_key, tool_name, status,
                attempt, summary, error_message, artifact_count, input_payload, output_payload,
                metadata, created_at, updated_at, heartbeat_at, started_at, completed_at
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s::jsonb, %s::jsonb,
                %s::jsonb, %s, %s, %s, %s, %s
            )
            ON CONFLICT (id) DO UPDATE SET
                session_id = EXCLUDED.session_id,
                turn_id = EXCLUDED.turn_id,
                trace_id = EXCLUDED.trace_id,
                call_id = EXCLUDED.call_id,
                tool_key = EXCLUDED.tool_key,
                tool_name = EXCLUDED.tool_name,
                status = EXCLUDED.status,
                attempt = EXCLUDED.attempt,
                summary = EXCLUDED.summary,
                error_message = EXCLUDED.error_message,
                artifact_count = EXCLUDED.artifact_count,
                input_payload = EXCLUDED.input_payload,
                output_payload = EXCLUDED.output_payload,
                metadata = EXCLUDED.metadata,
                created_at = EXCLUDED.created_at,
                updated_at = EXCLUDED.updated_at,
                heartbeat_at = EXCLUDED.heartbeat_at,
                started_at = EXCLUDED.started_at,
                completed_at = EXCLUDED.completed_at
            """,
            (
                job.id,
                job.session_id,
                job.turn_id,
                job.trace_id,
                job.call_id,
                job.tool_key,
                job.tool_name,
                job.status.value,
                job.attempt,
                job.summary,
                job.error_message,
                job.artifact_count,
                json.dumps(make_json_safe(job.input_payload), ensure_ascii=False),
                json.dumps(make_json_safe(job.output_payload), ensure_ascii=False),
                json.dumps(make_json_safe(job.metadata), ensure_ascii=False),
                job.created_at,
                job.updated_at,
                job.heartbeat_at,
                job.started_at,
                job.completed_at,
            ),
        )
        current = job.model_dump(mode="python")
        self._record_activity(cur, previous, current)
        job.metadata = current["metadata"]
        return job

    def _get_job_sync(self, job_id: str) -> ToolJobRecord | None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                return self.get_job_in_transaction(cur, job_id)

    def get_job_in_transaction(self, cur, job_id: str, *, for_update: bool = False) -> ToolJobRecord | None:
        cur.execute(f"SELECT * FROM {self._settings.database.postgres_tool_job_table} WHERE id=%s"
            + (" FOR UPDATE" if for_update else ""), (job_id,))
        row = cur.fetchone()
        return _job_from_row(row) if row else None

    def _list_jobs_sync(self, session_id: str | None = None) -> list[ToolJobRecord]:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                if session_id:
                    cur.execute(
                        f"""
                        SELECT * FROM {self._settings.database.postgres_tool_job_table}
                        WHERE session_id = %s
                        ORDER BY created_at DESC
                        """,
                        (session_id,),
                    )
                else:
                    cur.execute(
                        f"""
                        SELECT * FROM {self._settings.database.postgres_tool_job_table}
                        ORDER BY created_at DESC
                        """
                    )
                rows = cur.fetchall() or []
        return [_job_from_row(row) for row in rows]

    def _list_latest_jobs_for_sessions_sync(self, session_ids: list[str], tool_keys: list[str]) -> list[ToolJobRecord]:
        if not session_ids or not tool_keys:
            return []
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"""
                SELECT DISTINCT ON (session_id, tool_key) *
                FROM {self._settings.database.postgres_tool_job_table}
                WHERE session_id = ANY(%s) AND tool_key = ANY(%s)
                ORDER BY session_id, tool_key, created_at DESC, id DESC
            """, (session_ids, tool_keys))
            return [_job_from_row(row) for row in cur.fetchall() or []]

    def _save_artifact_sync(self, artifact: ToolArtifactRecord) -> ToolArtifactRecord:
        storage_mode = str(artifact.metadata.get("__storage_mode") or "path_only")
        content_text = str(artifact.metadata.get("__content_text") or "")
        metadata = _public_metadata(artifact.metadata)
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                job = lock_tool_authority(cur, self._settings, artifact.tool_job_id)
                if job is not None and (job["session_id"] != artifact.session_id or job["turn_id"] != artifact.turn_id
                    or job["tool_key"] != artifact.tool_key):
                    raise ValueError("Artifact differs from its ToolJob identity")
                cur.execute(
                    f"""
                    INSERT INTO {self._settings.database.postgres_tool_artifact_table} (
                        id, tool_job_id, session_id, turn_id, trace_id, tool_key, artifact_type,
                        label, path, storage_mode, content_text, metadata, created_at
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s::jsonb, %s
                    )
                    ON CONFLICT (id) DO UPDATE SET
                        tool_job_id = EXCLUDED.tool_job_id,
                        session_id = EXCLUDED.session_id,
                        turn_id = EXCLUDED.turn_id,
                        trace_id = EXCLUDED.trace_id,
                        tool_key = EXCLUDED.tool_key,
                        artifact_type = EXCLUDED.artifact_type,
                        label = EXCLUDED.label,
                        path = EXCLUDED.path,
                        storage_mode = EXCLUDED.storage_mode,
                        content_text = EXCLUDED.content_text,
                        metadata = EXCLUDED.metadata,
                        created_at = EXCLUDED.created_at
                    """,
                    (
                        artifact.id,
                        artifact.tool_job_id,
                        artifact.session_id,
                        artifact.turn_id,
                        artifact.trace_id,
                        artifact.tool_key,
                        artifact.artifact_type,
                        artifact.label,
                        artifact.path,
                        storage_mode,
                        content_text,
                        json.dumps(make_json_safe(metadata), ensure_ascii=False),
                        artifact.created_at,
                    ),
                )
        return artifact

    def _list_artifacts_sync(
        self,
        session_id: str | None = None,
        tool_job_id: str | None = None,
    ) -> list[ToolArtifactRecord]:
        conditions: list[str] = []
        params: list[object] = []
        if session_id:
            conditions.append("session_id = %s")
            params.append(session_id)
        if tool_job_id:
            conditions.append("tool_job_id = %s")
            params.append(tool_job_id)
        where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM {self._settings.database.postgres_tool_artifact_table}
                    {where_clause}
                    ORDER BY created_at ASC
                    """,
                    params,
                )
                rows = cur.fetchall() or []
        return [_artifact_from_row(row) for row in rows]

    def _get_artifact_sync(self, artifact_id: str) -> ToolArtifactRecord | None:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT * FROM {self._settings.database.postgres_tool_artifact_table} WHERE id = %s",
                    (artifact_id,),
                )
                row = cur.fetchone()
        return _artifact_from_row(row) if row else None

    def _list_artifacts_for_sessions_sync(
        self,
        session_ids: list[str],
    ) -> list[ToolArtifactRecord]:
        normalized_ids = list(
            dict.fromkeys(str(item).strip() for item in session_ids if str(item).strip())
        )
        if not normalized_ids:
            return []
        placeholders = ", ".join(["%s"] * len(normalized_ids))
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT * FROM {self._settings.database.postgres_tool_artifact_table}
                    WHERE session_id IN ({placeholders})
                    ORDER BY created_at ASC
                    """,
                    tuple(normalized_ids),
                )
                rows = cur.fetchall() or []
        return [_artifact_from_row(row) for row in rows]

    def _mark_stale_running_jobs_sync(self, timeout_seconds: int, job_ids: list[str] | None = None) -> list[ToolJobRecord]:
        with postgres_connect(self._settings) as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {self._settings.database.postgres_tool_job_table}
                        SET status = %s,
                        updated_at = now()
                    WHERE status = %s
                      AND NOT (metadata ? 'framework_binding_id')
                      AND (%s::text[] IS NULL OR id = ANY(%s::text[]))
                      AND COALESCE(heartbeat_at, updated_at)
                          < now() - (%s * INTERVAL '1 second')
                    RETURNING *
                    """,
                    (
                        ToolJobStatus.resume_requested.value,
                        ToolJobStatus.running.value,
                        job_ids,
                        job_ids,
                        timeout_seconds,
                    ),
                )
                rows = cur.fetchall() or []
        items = [_job_from_row(row) for row in rows]
        items.sort(key=lambda item: item.updated_at, reverse=True)
        return items


def _job_from_row(row: dict) -> ToolJobRecord:
    metadata = dict(row.get("metadata") or {})
    child_execution_identity_from_metadata(metadata)
    return ToolJobRecord(
        id=row["id"],
        session_id=row["session_id"],
        turn_id=row["turn_id"],
        trace_id=row["trace_id"],
        call_id=row["call_id"],
        tool_key=row["tool_key"],
        tool_name=row["tool_name"],
        status=ToolJobStatus(row["status"]),
        attempt=int(row.get("attempt") or 1),
        input_payload=dict(row.get("input_payload") or {}),
        output_payload=dict(row.get("output_payload") or {}),
        summary=row.get("summary") or "",
        error_message=row.get("error_message"),
        artifact_count=int(row.get("artifact_count") or 0),
        created_at=ensure_utc_datetime(row["created_at"]) or datetime.utcnow(),
        updated_at=ensure_utc_datetime(row["updated_at"]) or datetime.utcnow(),
        heartbeat_at=ensure_utc_datetime(row.get("heartbeat_at")),
        started_at=ensure_utc_datetime(row.get("started_at")),
        completed_at=ensure_utc_datetime(row.get("completed_at")),
        metadata=metadata,
    )


def _artifact_from_row(row: dict) -> ToolArtifactRecord:
    metadata = dict(row.get("metadata") or {})
    storage_mode = row.get("storage_mode")
    if storage_mode:
        metadata["__storage_mode"] = storage_mode
    content_text = str(row.get("content_text") or "")
    if content_text:
        metadata["__content_text"] = content_text
    return ToolArtifactRecord(
        id=row["id"],
        tool_job_id=row["tool_job_id"],
        session_id=row["session_id"],
        turn_id=row["turn_id"],
        trace_id=row["trace_id"],
        tool_key=row["tool_key"],
        artifact_type=row["artifact_type"],
        label=row.get("label"),
        path=row["path"],
        created_at=ensure_utc_datetime(row["created_at"]) or datetime.utcnow(),
        metadata=metadata,
    )


def _public_metadata(metadata: dict) -> dict:
    return {key: value for key, value in (metadata or {}).items() if not str(key).startswith("__")}
