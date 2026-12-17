"""Read-only retention dependency audit for verified backup manifests."""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.agent_task import TERMINAL_AGENT_TASK_STATUSES
from src.runtime.framework_backup_manifest import FrameworkBackupManifest, verify_backup_manifest_with_digest
from src.runtime.framework_database_backup_inventory import (
    FrameworkModelCallRetentionReference, runner_references_requiring_preservation,
)


class FrameworkBackupRetentionAudit(BaseModel):
    """Evidence for reviewing retention without selecting or deleting data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1,2,3,4] = 1
    manifest_id: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["selected_closure", "database_inventory"]
    status: Literal["complete", "incomplete"]
    checkpoint_scope_count: int = Field(ge=1, strict=True)
    checkpoint_count: int = Field(ge=1, strict=True)
    runtime_binding_count: int = Field(ge=0, strict=True)
    task_activity_captured: bool = False
    task_reference_count: int = Field(ge=0, strict=True)
    preservation_task_ids: tuple[str, ...] = ()
    unbound_task_reference_count: int | None = Field(default=None, ge=0, strict=True, exclude_if=lambda value: value is None)
    tool_job_activity_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    tool_job_reference_count: int | None = Field(default=None, ge=0, strict=True, exclude_if=lambda value: value is None)
    preservation_tool_job_ids: tuple[str, ...] | None = Field(default=None, exclude_if=lambda value: value is None)
    model_call_activity_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    model_call_reference_count: int | None = Field(default=None, ge=0, strict=True, exclude_if=lambda value: value is None)
    preservation_model_calls: tuple[FrameworkModelCallRetentionReference, ...] | None = Field(
        default=None, exclude_if=lambda value: value is None)
    approval_activity_captured: bool = False
    approval_application_captured: bool | None = Field(default=None, exclude_if=lambda value: value is None)
    approval_reference_count: int = Field(ge=0, strict=True)
    preservation_approval_ids: tuple[str, ...] = ()
    resource_cleanup_activity_captured: bool = False
    resource_cleanup_reference_count: int = Field(ge=0, strict=True)
    preservation_cleanup_task_ids: tuple[str, ...] = ()
    resource_cleanup_query_activity_captured: bool = False
    resource_cleanup_query_reference_count: int = Field(ge=0, strict=True)
    preservation_cleanup_query_ids: tuple[str, ...] = ()
    resource_allocation_activity_captured: bool = False
    resource_allocation_reference_count: int = Field(ge=0, strict=True)
    preservation_allocation_ids: tuple[str, ...] = ()
    runner_reconciliation_captured: bool = False
    runner_reconciliation_reference_count: int = Field(ge=0, strict=True)
    preservation_runner_task_ids: tuple[str, ...] = ()
    memory_activity_captured: bool = False
    memory_reference_count: int = Field(ge=0, strict=True)
    preservation_memory_operation_ids: tuple[str, ...] = ()
    unresolved_parent_ids: tuple[str, ...] = ()
    issues: tuple[Literal[
        "checkpoint_ancestor_unresolved", "full_inventory_unavailable",
        "task_activity_unavailable",
        "tool_job_activity_unavailable",
        "session_activity_unavailable",
        "approval_activity_unavailable",
        "approval_application_unavailable",
        "resource_cleanup_activity_unavailable",
        "resource_cleanup_query_activity_unavailable",
        "resource_allocation_activity_unavailable",
        "runner_reconciliation_unavailable",
        "runner_recovery_files_unavailable",
        "memory_activity_unavailable",
        "model_call_activity_unavailable",
    ], ...] = ()


def audit_backup_retention(path: Path) -> FrameworkBackupRetentionAudit:
    """Verify manifest bytes and expose checkpoint dependency gaps.

    This is deliberately an audit only. It never infers a retention duration,
    prunes an archive, rewrites a manifest or contacts a backing service.
    """

    manifest, digest = verify_backup_manifest_with_digest(path)
    return summarize_backup_retention(manifest, digest)


def _preservation_allocation_ids(inventory):
    """Keep allocations without a unique, matching completion receipt."""
    by_allocation = {}
    for receipt in inventory.resource_cleanup_references:
        by_allocation.setdefault(receipt.allocation_id, []).append(receipt)

    def confirmed(item):
        receipts = by_allocation.get(item.allocation_id, ())
        if not inventory.resource_cleanup_activity_captured or len(receipts) != 1:
            return False
        receipt = receipts[0]
        return (item.state == "bound" and item.bound_at is not None
            and item.resource_type == "docker" and item.resource_id is not None
            and item.external_resource_id is not None and receipt.status == "completed"
            and receipt.reconciliation_status == "completed" and receipt.completed_at is not None
            and (receipt.resource_type, receipt.resource_id, receipt.external_resource_id)
                == (item.resource_type, item.resource_id, item.external_resource_id))

    return tuple(sorted({item.allocation_id for item in inventory.resource_allocation_references
        if not confirmed(item)}))


def summarize_backup_retention(manifest: FrameworkBackupManifest, digest: str) -> FrameworkBackupRetentionAudit:
    """Evaluate retention against the caller's verified manifest."""
    inventory = manifest.database_inventory
    if inventory is None:
        unresolved = ()
        scope_count = 1
        checkpoint_count = len(manifest.closure.checkpoint_ids)
        binding_count = 1
        task_activity_captured = False
        task_count = 0
        preservation_tasks = ()
        approval_activity_captured = False
        approval_count = 0
        preservation_approvals = ()
        resource_cleanup_activity_captured = False
        cleanup_count = 0
        preservation_cleanup_tasks = ()
        resource_cleanup_query_activity_captured = False
        cleanup_query_count = 0
        preservation_cleanup_queries = ()
        resource_allocation_activity_captured = False
        allocation_count = 0
        preservation_allocations = ()
        runner_reconciliation_captured = False
        runner_count = 0
        preservation_runner_tasks = ()
        memory_activity_captured = False
        memory_count = 0
        preservation_memory_operations = ()
        issues = ("full_inventory_unavailable",)
        scope = "selected_closure"
    else:
        unresolved = tuple(sorted({parent for scope_item in inventory.checkpoint_scopes
            for parent in scope_item.unresolved_parent_ids}))
        scope_count = len(inventory.checkpoint_scopes)
        checkpoint_count = sum(len(scope_item.checkpoint_parents) for scope_item in inventory.checkpoint_scopes)
        binding_count = len(inventory.runtime_bindings)
        task_activity_captured = inventory.task_activity_captured
        tasks = (*inventory.task_references, *(inventory.unbound_task_references or ()))
        task_count = len(tasks)
        settled_statuses = TERMINAL_AGENT_TASK_STATUSES - {"paused", "recovery_required"}
        preserve_result_statuses = {
            "waiting_approval", "recovery_required", "unknown", "unknown_effect",
            "reconciliation_required",
        }
        preservation_tasks = tuple(sorted({item.task_id for item in tasks
            if item.status not in settled_statuses or item.result_status in preserve_result_statuses}))
        approval_activity_captured = inventory.approval_activity_captured
        approval_count = len(inventory.approval_references)
        preservation_approvals = tuple(sorted({item.approval_id for item in inventory.approval_references
            if item.status == "pending" or item.journal_state in {"queued", "sending"}}))
        issue_values = []
        if unresolved:
            issue_values.append("checkpoint_ancestor_unresolved")
        if not task_activity_captured:
            issue_values.append("task_activity_unavailable")
        if not approval_activity_captured:
            issue_values.append("approval_activity_unavailable")
        resource_cleanup_activity_captured = inventory.resource_cleanup_activity_captured
        cleanup_count = len(inventory.resource_cleanup_references)
        preservation_cleanup_tasks = tuple(sorted({item.task_id for item in inventory.resource_cleanup_references
            if item.reconciliation_status != "completed" or item.status in {"running", "failed"}}))
        resource_cleanup_query_activity_captured = inventory.resource_cleanup_query_activity_captured
        cleanup_query_count = len(inventory.resource_cleanup_query_references)
        preservation_cleanup_queries = tuple(sorted({item.query_id for item in inventory.resource_cleanup_query_references
            if item.status == "pending"}))
        resource_allocation_activity_captured = inventory.resource_allocation_activity_captured
        allocation_count = len(inventory.resource_allocation_references)
        preservation_allocations = _preservation_allocation_ids(inventory)
        runner_reconciliation_captured = inventory.runner_reconciliation_captured
        runner_count = len(inventory.runner_reconciliation_references)
        preservation_runner_tasks = tuple(sorted({item.task_id for item in
            runner_references_requiring_preservation(inventory.runner_reconciliation_references)}))
        memory_activity_captured = inventory.memory_activity_captured
        memory_count = len(inventory.memory_references)
        preservation_memory_operations = tuple(sorted({item.operation_id for item in inventory.memory_references
            if item.status not in {"completed", "verified", "recorded", "response_saved", "applied"}}))
        # Older inventory files do not contain these fields. Only current
        # captures with explicit absence evidence become incomplete here.
        fields = inventory.model_fields_set
        if (("resource_cleanup_activity_captured" in fields
             or "resource_cleanup" in inventory.table_presence)
                and not resource_cleanup_activity_captured):
            issue_values.append("resource_cleanup_activity_unavailable")
        if (("resource_cleanup_query_activity_captured" in fields
             or "resource_cleanup_query" in inventory.table_presence)
                and not resource_cleanup_query_activity_captured):
            issue_values.append("resource_cleanup_query_activity_unavailable")
        if (("resource_allocation_activity_captured" in fields
             or "resource_allocation" in inventory.table_presence)
                and not resource_allocation_activity_captured):
            issue_values.append("resource_allocation_activity_unavailable")
        if "runner_reconciliation_captured" in fields and not runner_reconciliation_captured:
            issue_values.append("runner_reconciliation_unavailable")
        if preservation_runner_tasks and manifest.runner_archive is None:
            issue_values.append("runner_recovery_files_unavailable")
        if (("memory_activity_captured" in fields
             or any(label in inventory.table_presence for label in (
                 "memory", "memory_embedding_operations", "memory_vector_replicas",
                 "memory_vector_queries", "memory_vector_repairs")))
                and not memory_activity_captured):
            issue_values.append("memory_activity_unavailable")
        issues = tuple(issue_values)
        scope = "database_inventory"
    model_fields={}
    if inventory is not None and inventory.schema_version>=3:
        calls=inventory.model_call_references
        model_fields={"schema_version":2,"model_call_activity_captured":inventory.model_call_activity_captured,
            "model_call_reference_count":len(calls),
            "preservation_model_calls":tuple(sorted((value for value in calls if value.phase!="completed"),
                key=lambda value:(value.binding_id,value.attempt_id)))}
        if not inventory.model_call_activity_captured:
            issues=(*issues,"model_call_activity_unavailable")
    if inventory is not None and inventory.schema_version>=5:
        model_fields.update(schema_version=3,approval_application_captured=inventory.approval_application_captured)
        preservation_approvals=tuple(sorted({value.approval_id for value in inventory.approval_references
            if value.status=="pending" or value.journal_state in {"queued","sending"}
            or (value.status in {"approved","denied"} and (not value.journal_application_captured
                or (value.binding_id is not None and value.journal_applied_at is None)))}))
        if not inventory.approval_application_captured:
            issues=(*issues,"approval_application_unavailable")
    if inventory is not None and inventory.schema_version >= 7:
        jobs = inventory.tool_job_references
        captured = inventory.table_presence["tool_job"]
        if not captured:
            issues = (*issues, "tool_job_activity_unavailable")
        if not inventory.table_presence["session"]:
            issues = (*issues, "session_activity_unavailable")
        # A decision or a null started_at never settles a waiting ToolJob.
        decisions = {item.approval_id: item.status for item in inventory.approval_references}
        expected = {"completed": "approved", "denied": "denied"}
        pending = [job for job in jobs if job.status not in expected
            or (job.status == "denied" and not job.approval_ids)
            or any(decisions[key] != expected[job.status] for key in job.approval_ids)]
        preservation_approvals = tuple(sorted(set(preservation_approvals).union(
            approval_id for job in pending for approval_id in job.approval_ids)))
        model_fields.update(schema_version=4, unbound_task_reference_count=len(inventory.unbound_task_references),
            tool_job_activity_captured=captured, tool_job_reference_count=len(jobs),
            preservation_tool_job_ids=tuple(sorted(job.tool_job_id for job in pending)))
    return FrameworkBackupRetentionAudit(**model_fields,
        manifest_id=manifest.manifest_id,
        manifest_sha256=digest,
        scope=scope,
        status="incomplete" if issues else "complete",
        checkpoint_scope_count=scope_count,
        checkpoint_count=checkpoint_count,
        runtime_binding_count=binding_count,
        task_activity_captured=task_activity_captured,
        task_reference_count=task_count,
        preservation_task_ids=preservation_tasks,
        approval_activity_captured=approval_activity_captured,
        approval_reference_count=approval_count,
        preservation_approval_ids=preservation_approvals,
        resource_cleanup_activity_captured=resource_cleanup_activity_captured,
        resource_cleanup_reference_count=cleanup_count,
        preservation_cleanup_task_ids=preservation_cleanup_tasks,
        resource_cleanup_query_activity_captured=resource_cleanup_query_activity_captured,
        resource_cleanup_query_reference_count=cleanup_query_count,
        preservation_cleanup_query_ids=preservation_cleanup_queries,
        resource_allocation_activity_captured=resource_allocation_activity_captured,
        resource_allocation_reference_count=allocation_count,
        preservation_allocation_ids=preservation_allocations,
        runner_reconciliation_captured=runner_reconciliation_captured,
        runner_reconciliation_reference_count=runner_count,
        preservation_runner_task_ids=preservation_runner_tasks,
        memory_activity_captured=memory_activity_captured,
        memory_reference_count=memory_count,
        preservation_memory_operation_ids=preservation_memory_operations,
        unresolved_parent_ids=unresolved,
        issues=issues,
    )
