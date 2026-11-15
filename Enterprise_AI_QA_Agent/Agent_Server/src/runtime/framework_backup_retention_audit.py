"""Read-only retention dependency audit for verified backup manifests."""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.runtime.framework_backup_manifest import verify_backup_manifest


class FrameworkBackupRetentionAudit(BaseModel):
    """Evidence for reviewing retention without selecting or deleting data."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    manifest_id: str = Field(min_length=1)
    manifest_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope: Literal["selected_closure", "database_inventory"]
    status: Literal["complete", "incomplete"]
    checkpoint_scope_count: int = Field(ge=1, strict=True)
    checkpoint_count: int = Field(ge=1, strict=True)
    runtime_binding_count: int = Field(ge=0, strict=True)
    unresolved_parent_ids: tuple[str, ...] = ()
    issues: tuple[Literal[
        "checkpoint_ancestor_unresolved", "full_inventory_unavailable",
    ], ...] = ()


def audit_backup_retention(path: Path) -> FrameworkBackupRetentionAudit:
    """Verify manifest bytes and expose checkpoint dependency gaps.

    This is deliberately an audit only. It never infers a retention duration,
    prunes an archive, rewrites a manifest or contacts a backing service.
    """

    path = Path(path)
    manifest = verify_backup_manifest(path)
    inventory = manifest.database_inventory
    if inventory is None:
        unresolved = ()
        scope_count = 1
        checkpoint_count = len(manifest.closure.checkpoint_ids)
        binding_count = 1
        issues = ("full_inventory_unavailable",)
        scope = "selected_closure"
    else:
        unresolved = tuple(sorted({parent for scope_item in inventory.checkpoint_scopes
            for parent in scope_item.unresolved_parent_ids}))
        scope_count = len(inventory.checkpoint_scopes)
        checkpoint_count = sum(len(scope_item.checkpoint_parents) for scope_item in inventory.checkpoint_scopes)
        binding_count = len(inventory.runtime_bindings)
        issues = ("checkpoint_ancestor_unresolved",) if unresolved else ()
        scope = "database_inventory"
    return FrameworkBackupRetentionAudit(
        manifest_id=manifest.manifest_id,
        manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
        scope=scope,
        status="incomplete" if issues else "complete",
        checkpoint_scope_count=scope_count,
        checkpoint_count=checkpoint_count,
        runtime_binding_count=binding_count,
        unresolved_parent_ids=unresolved,
        issues=issues,
    )
