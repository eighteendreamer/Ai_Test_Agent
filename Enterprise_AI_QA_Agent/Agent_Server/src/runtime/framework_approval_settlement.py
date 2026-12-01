"""Settle a proven approval application result without granting execution or writes.

No upstream counterpart (checked: existing approval reconciliation/finalization,
message settling, v4 §10.1 A2-3): task settlement is a platform transaction, not
a native continuation. Keep this grant outside immutable result/commit assets.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.runtime.framework_approval_finalization import _context, _material, _require, _save, _stage, OWNER_FIELDS
from src.runtime.framework_application_projection import require_application_commit
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_message_stage import (
    FrameworkApprovalSettlementLink, FrameworkApprovalSettlementProof,
    FrameworkApprovalPausedSettlementLink, FrameworkApprovalPausedSettlementProof,
)
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.session import ExecutionRequest


SCOPE = "application_settlement"
PAUSED_SCOPE = "paused_application_settlement"


def is_settlement_task(row):
    proof = (row["input_payload"] or {}).get("recovery_proof") or {}
    return isinstance(proof, dict) and proof.get("scope") in (SCOPE, PAUSED_SCOPE)


def is_paused_settlement_task(row):
    proof = (row["input_payload"] or {}).get("recovery_proof") or {}
    return isinstance(proof, dict) and proof.get("scope") == PAUSED_SCOPE


def is_paused_settlement_work(row):
    return is_paused_settlement_task(row) or (row["operation"] == "framework_reconcile"
        and (row["input_payload"] or {}).get("application_scope") == PAUSED_SCOPE)


def settlement_status(row):
    return "paused" if is_paused_settlement_task(row) else "completed"


def _links_field(stage):
    return ("approval_paused_settlements" if "paused_runtime_result_asset" in (stage.source_manifest or {})
        else "approval_settlements")


@dataclass(frozen=True)
class ApprovalSettlementSource:
    """Different original scopes consumed by the SAME settlement algorithm."""
    stage: object
    asset: object
    producer: dict
    commit: object
    paused: bool

    @property
    def links_field(self):
        return _links_field(self.stage)

    @property
    def links(self):
        return getattr(self.stage, self.links_field)

    @property
    def latest(self):
        links = self.links or ([] if self.paused else self.stage.approval_finalizations)
        if links:
            return links[-1].task_id, links[-1].owner_attempt_id, links[-1].owner_epoch
        return self.asset.task_id, self.asset.attempt_id, self.asset.owner_epoch

    @property
    def result_reference(self):
        return self.commit.snapshot_id if self.paused else self.stage.result_reference

    @property
    def link_type(self):
        return FrameworkApprovalPausedSettlementLink if self.paused else FrameworkApprovalSettlementLink

    @property
    def proof_type(self):
        return FrameworkApprovalPausedSettlementProof if self.paused else FrameworkApprovalSettlementProof

    @property
    def minimum_version(self):
        return 43 if self.paused else 23


@dataclass(frozen=True)
class ApprovalSettlementPreparation:
    source: ApprovalSettlementSource
    budget: object
    predecessor_epoch: int


def _source(cur, settings, session, binding, stage):
    _require(stage is not None, "Approval settlement requires its original message stage")
    paused = "paused_runtime_result_asset" in (stage.source_manifest or {})
    if not paused:
        commit = _committed(cur, settings, session, binding, stage)
        asset, producer = _material(cur, settings, binding, stage)
    else:
        from src.runtime.framework_application_projection import CONTROL_KEYS, require_paused_application_commit
        from src.schemas.framework_runtime_result import FrameworkPausedRuntimeResultAsset

        _require(stage.phase == "runtime_submitted", "Paused settlement requires its original submitted runtime")
        commit = require_paused_application_commit(cur, settings, session, binding, stage)
        asset = FrameworkPausedRuntimeResultAsset.model_validate(stage.source_manifest["paused_runtime_result_asset"])
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (asset.task_id,))
        producer = cur.fetchone()
        control = {key: value for key, value in (session["metadata"].get("control") or {}).items() if key in CONTROL_KEYS}
        _require(producer is not None and session["status"] in {"paused", "running"} and control == commit.control,
            "Paused settlement original producer or Session control changed")
    return ApprovalSettlementSource(stage, asset, producer, commit, paused)


def _committed(cur, settings, session, binding, stage):
    _require(stage is not None and stage.phase == "projected", "Approval settlement requires projected stage")
    request = ExecutionRequest.model_validate(stage.execution_request)
    _require(request.runtime_binding == binding and request.session_id == binding.session_id
        and request.turn_id == binding.turn_id, "Approval settlement execution request changed")
    commit = require_application_commit(cur, settings, session, binding, stage)
    _require(stage.result_reference == (commit.output_message_id or commit.snapshot_id),
        "Projected approval differs from its committed result reference")
    return commit


def _require_input(cur, settings, row, binding):
    from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore

    expected = (PostgresAgentTaskStore._input_hash("approval_resume_v2", {
        "decision": (row["input_payload"].get("approval") or {}).get("status"),
        "runtime_binding_fingerprint": binding.fingerprint}, reference_id=row["reference_id"])
        if row["operation"] == "approval_resume" else approval_value_hash(row["input_payload"]))
    _require(row["input_hash"] == expected, "Approval settlement predecessor input changed")
    if row["operation"] == "approval_recover":
        from src.runtime.framework_approval_recovery import require_successor_lineage

        require_successor_lineage(cur, settings, row)


def prepare_approval_settlement(cur, settings, session, binding, origin):
    stage = _stage(cur, settings, binding)
    paused_material = stage is not None and "paused_runtime_result_asset" in (stage.source_manifest or {})
    if stage is None or (stage.phase != "projected" and not paused_material):
        return None
    source = _source(cur, settings, session, binding, stage)
    expected = source.latest
    _require((origin["id"], origin["attempt_id"]) == expected[:2] and expected[2] is not None,
        "Approval settlement origin is not the latest predecessor")
    budget = _context(cur, settings, session, binding, stage, source.asset, origin)
    _require_input(cur, settings, origin, binding)
    return ApprovalSettlementPreparation(source, budget, expected[2])


def validate_settlement_link(cur, settings, row, *, current=False, adopting=False):
    binding = RuntimeBinding.model_validate(row["runtime_binding"])
    stage = _stage(cur, settings, binding)
    cur.execute(f"SELECT id,status,metadata,project_id::text AS project_id "
        f"FROM {settings.database.postgres_session_table} WHERE id=%s", (binding.session_id,))
    session = cur.fetchone()
    source = _source(cur, settings, session, binding, stage)
    asset, producer, commit = source.asset, source.producer, source.commit
    proof = source.proof_type.model_validate((row["input_payload"] or {}).get("recovery_proof"))
    links = [link for link in source.links if link.task_id == row["id"]]
    _require(len(links) == 1, "Approval settlement has no scoped admission")
    link = links[0]
    envelope = ("session_id", "turn_id", "project_id", "request_id", "trace_id", "run_id", "run_item_id", "root_trace_id")
    _require(row["operation"] == "approval_recover" and all(row[field] == producer[field] for field in envelope)
        and row["reference_id"] == producer["reference_id"]
        and row["input_hash"] == approval_value_hash(row["input_payload"])
        and row["input_payload"].get("approval") == producer["input_payload"].get("approval")
        and row["input_payload"].get("decision_id") == producer["input_payload"].get("decision_id"),
        "Approval settlement successor changed its original task envelope")
    _require(proof.settlement.model_dump(mode="json") == link.model_dump(mode="json", exclude=OWNER_FIELDS)
        and proof.origin_task_id == link.predecessor_task_id and proof.origin_attempt_id == link.predecessor_attempt_id,
        "Approval settlement successor differs from its frozen lineage")
    _require(adopting or link.owner_attempt_id is None or row["attempt_id"] == link.owner_attempt_id,
        "Approval settlement captured task attempt changed")
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (link.predecessor_task_id,))
    origin = cur.fetchone()
    _require(origin is not None and origin["attempt_id"] == link.predecessor_attempt_id,
        "Approval settlement predecessor attempt changed")
    _require_input(cur, settings, origin, binding)
    budget = _context(cur, settings, session, binding, stage, asset, origin, current=current)
    _require(link.budget_sha256 == approval_value_hash(budget.model_dump(mode="json"))
        and link.source_sha256 == stage.source_sha256 and link.execution_sha256 == stage.execution_sha256
        and link.result_reference == source.result_reference
        and link.result_sha256 == approval_value_hash(commit.model_dump(mode="json"))
        and link.model_calls_sha256 == commit.model_calls_sha256,
        "Approval settlement committed facts changed after admission")
    return stage, asset, link, session, commit


def require_settlement_claim(cur, settings, row, owner, *, observing_expiry=False):
    stage, asset, link, session, commit = validate_settlement_link(cur, settings, row, current=True)
    _require(getattr(stage, _links_field(stage))[-1].task_id == row["id"]
        and owner["task_id"] in {row["parent_task_id"], row["id"]},
        "Approval settlement is not the current successor")
    if link.owner_attempt_id is not None:
        _require(row["status"] in ({"claimed", "waiting_resource", "running"} if observing_expiry else {"claimed", "waiting_resource"})
            and (owner["task_id"], owner["attempt_id"], owner["owner_epoch"])
                == (row["id"], link.owner_attempt_id, link.owner_epoch),
            "Approval settlement captured claim changed")
    return commit


def adopt_settlement_owner(cur, settings, row, owner):
    from src.runtime.postgres_runtime_owner import assert_runtime_owner

    assert_runtime_owner(cur, settings, owner, states=("claimed",))
    stage, asset, link, session, commit = validate_settlement_link(cur, settings, row, current=True, adopting=True)
    links_field = _links_field(stage)
    links = getattr(stage, links_field)
    _require(links[-1].task_id == row["id"], "Approval settlement is no longer current")
    adopted = link.model_copy(update={"owner_attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch})
    return _save(cur, settings, stage.model_copy(update={
        links_field: [*links[:-1], adopted]}))


def require_projected_approval_settlement(cur, settings, session, row, owner, stage):
    source = _source(cur, settings, session, owner.binding, stage)
    commit, asset = source.commit, source.asset
    _require((row["id"], row["attempt_id"], owner.owner_epoch) == source.latest,
        "Projected approval settlement has no current owner admission")
    if row["operation"] == "approval_recover":
        from src.runtime.framework_approval_finalization import is_finalization_task
        from src.runtime.framework_approval_recovery import require_successor_lineage, require_successor_proof

        if is_settlement_task(row) or is_finalization_task(row):
            require_successor_proof(cur, settings, row)
        else:
            # The original native successor has already produced this commit.
            # Recheck its issuance, not eligibility for a second graph run.
            proof = require_successor_lineage(cur, settings, row)
            _require(row["id"] == asset.task_id and proof.get("schema_version") == 1
                and proof.get("scope") is None, "Projected producer has no original native recovery lineage")
    _context(cur, settings, session, owner.binding, stage, asset, row, recovering=False)
    _require_input(cur, settings, row, owner.binding)
    if source.paused:
        from src.runtime.postgres_runtime_owner import assert_runtime_owner

        _require(is_paused_settlement_task(row), "Paused successor settlement requires its distinct scope")
        assert_runtime_owner(cur, settings, owner)
    return commit


def require_paused_settlement_entry(cur, tasks, session, binding, row, owner):
    """Return the exact retained commit for scoped reconciliation/settlement."""
    if binding is None or row["operation"] not in {"framework_reconcile", "approval_recover"}:
        return None
    stage = _stage(cur, tasks._settings, binding)
    if stage is None or "paused_runtime_result_asset" not in (stage.source_manifest or {}):
        return None
    if row["operation"] == "framework_reconcile":
        from src.runtime.framework_approval_recovery import require_reconciliation_claim

        _require((row["input_payload"] or {}).get("application_scope") == PAUSED_SCOPE
            and row["input_hash"] == approval_value_hash(row["input_payload"]),
            "Paused reconciliation differs from its issued application scope")
        origin = require_reconciliation_claim(cur, tasks, session, binding, row, owner)
        prepared = prepare_approval_settlement(cur, tasks._settings, session, binding, origin)
        return prepared.source.commit if prepared is not None and prepared.source.paused else None
    if not is_paused_settlement_task(row):
        return None
    from src.runtime.framework_approval_recovery import require_successor_proof

    require_successor_proof(cur, tasks._settings, row)
    return require_settlement_claim(cur, tasks._settings, row, owner,
        observing_expiry=row["status"] == "running" and not session["lease_active"])


def _original_paused_commit(cur, settings, session, row, binding, owner_epoch, stage):
    """Authenticate original application facts without granting live authority."""
    from src.runtime.framework_application_projection import CONTROL_KEYS, require_paused_application_commit
    from src.schemas.framework_runtime_result import FrameworkPausedRuntimeResultAsset

    commit = require_paused_application_commit(cur, settings, session, binding, stage)
    asset = FrameworkPausedRuntimeResultAsset.model_validate(stage.source_manifest["paused_runtime_result_asset"])
    _require((row["id"], row["attempt_id"], owner_epoch)
        == (commit.task_id, commit.attempt_id, commit.owner_epoch),
        "Paused approval settlement requires its original producer owner")
    control = {key: value for key, value in (session["metadata"].get("control") or {}).items() if key in CONTROL_KEYS}
    _require(session["status"] == "paused" and control == commit.control,
        "Paused approval settlement differs from its committed Session control")
    _context(cur, settings, session, binding, stage, asset, row, recovering=False)
    _require_input(cur, settings, row, binding)
    return commit


def require_original_paused_approval_settlement(cur, settings, session, row, owner, stage):
    """Settle the original live producer only; no successor or execution grant."""
    from src.runtime.postgres_runtime_owner import assert_runtime_owner

    commit = _original_paused_commit(cur, settings, session, row, owner.binding, owner.owner_epoch, stage)
    # Original/native/part reads may block. A pre-read lease observation does
    # not authorize the existing Task/attempt/status write kernel afterwards.
    assert_runtime_owner(cur, settings, owner)
    return commit


def require_paused_expiry_observation(cur, settings, session, row, binding, saved_owner):
    """Recognize a lost original attempt while preserving its proven pause.

    No upstream counterpart (checked: original claim expiry kernel, original
    paused settlement/proof reader, v4 §11): observing lost authority neither
    settles Task nor admits a continuation. No expired owner is synthesized.
    """
    if (binding is None or row["operation"] not in {"approval_resume", "approval_recover"}
        or row["status"] != "running" or session["lease_active"]):
        return False
    stage = _stage(cur, settings, binding)
    if stage is None or "paused_runtime_result_asset" not in (stage.source_manifest or {}):
        return False
    _original_paused_commit(cur, settings, session, row, binding, saved_owner["owner_epoch"], stage)
    _require(saved_owner["execution_state"] == "running"
        and (saved_owner["task_id"], saved_owner["attempt_id"], saved_owner["worker_id"], saved_owner["owner_token"])
            == (row["id"], row["attempt_id"], row["worker_id"], row["lease_token"])
        and session["metadata"].get("turn_lease_turn_id") == binding.turn_id
        and session["metadata"].get("turn_lease_token") == row["lease_token"],
        "Paused expiry observation differs from its original physical owner")
    cur.execute("SELECT %s::timestamptz <= clock_timestamp() AS expired",
        (session["metadata"].get("turn_lease_expires_at"),))
    _require(cur.fetchone()["expired"], "Paused expiry observation requires an expired original Session lease")
    return True
