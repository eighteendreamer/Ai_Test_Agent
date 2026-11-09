"""Generation material helpers for the existing progress/parking state machine.

No upstream counterpart (checked: initial wait state, original progress chain,
shared applied tool reader, v4 §7.3/§9.2): a new native batch advances ledger
material, never the root admission or logical RunItem Attempt.
"""
from typing import Any

from pydantic import TypeAdapter

from src.application.deep_agents.framework_transcript import serialize_messages
from src.application.deep_agents.native_approval_batch import require_historical_tool_interrupts_original
from src.application.models.framework_model_budget_projection import capture_model_budget_material
from src.application.runtime.controlled_case_wait_projection import project_controlled_approval_generation, wait_native_messages
from src.application.runtime.tool_messages import waiting_tool_record
from src.runtime.controlled_case_approval_state import _events
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.framework_tool_materials import read_unapproved_tool_materials, read_projected_job_outputs
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.postgres_tool_job_store import _job_from_row
from src.schemas.controlled_case_approval_progress import ControlledCaseApprovalGenerationAsset
from src.schemas.controlled_case_task_input import parse_controlled_case_task_input
from src.schemas.framework_approval import NativeToolInterrupt, approval_value_hash
from src.schemas.session import ToolApprovalRequest


def _require(condition, message):
    if not condition:
        raise FrameworkApprovalRecoveryRequired(message)


def _projection(progress, cur, saved, parent, material, native, natives, approvals, log, budget, *, retained_materials=None):
    settings, binding = progress._settings, saved.origin_command.runtime_binding
    waiting = []
    for frozen in approvals:
        cur.execute(f"SELECT * FROM {settings.database.postgres_approval_table} WHERE id=%s FOR SHARE", (frozen.id,))
        actual = ToolApprovalRequest.model_validate(cur.fetchone())
        _require(frozen.model_dump(mode='json', exclude={'status', 'resolved_at', 'decision_note'})
            == actual.model_dump(mode='json', exclude={'status', 'resolved_at', 'decision_note'}),
            "Controlled generation changed its original approval")
        cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE id=%s FOR SHARE",
            (frozen.metadata['tool_job_id'],))
        waiting.append(waiting_tool_record(frozen, _job_from_row(cur.fetchone())))
    applied = (*[m for m in parent.tool_materials if m.record.approval_id is not None], material)
    allowed = (None if retained_materials is None else
        {(m.source.source_message_id, m.source.tool_call_id) for m in retained_materials})
    # Filter only the later, not-yet-retained pending task result. The original
    # reduced native messages still expose and authenticate every new ToolMessage.
    messages = wait_native_messages(native, retained_sources=allowed)
    pending_jobs = {a.metadata['tool_job_id'] for a in approvals}
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE session_id=%s AND turn_id=%s "
        "ORDER BY id FOR SHARE", (binding.session_id, binding.turn_id))
    # Fresh retention must cover ALL nonpending Turn jobs. Historical reads
    # authenticate exactly that frozen set, never jobs from a later generation.
    retained_jobs = None if retained_materials is None else {m.record.job_id for m in retained_materials}
    jobs = [_job_from_row(r) for r in cur.fetchall() if r['id'] not in pending_jobs
        and (retained_jobs is None or r['id'] in retained_jobs)]
    prepared = saved.origin['input_payload']['case_execution_input']
    prepared = parse_controlled_case_task_input(prepared)
    materials = read_unapproved_tool_materials(prepared.graph_input, binding, messages, jobs, event_log=log,
        projected_outputs=read_projected_job_outputs(cur, settings, jobs), applied_materials=applied)
    state = project_controlled_approval_generation(prepared, parent, material, messages, natives, approvals,
        waiting, materials, log, budget)
    return materials, state


def retain_generation(progress, cur, saved, task, parent, material, plan, proposals, event_log, capabilities):
    waits, binding = progress._continuations._submission._waits, task.runtime_binding
    _require(len(parent.natives) == 1, "Controlled generation cannot advance before original sibling closure")
    projected = waits._projection.project_many_in_transaction(cur, task.runtime_owner, proposals)
    for item in projected:
        _require(item.approval.status.value == 'pending' and item.approval.resolved_at is None
            and waits._projection._journal.get_receipt_in_transaction(cur, item.approval.id) is None,
            "Controlled generation cannot replace an original decision")
    natives = tuple(NativeToolInterrupt.model_validate(p.link.model_dump(mode='json', include=set(NativeToolInterrupt.model_fields)))
        for p in projected)
    source = progress._source(cur, saved, task.runtime_owner.owner_epoch)
    from src.application.deep_agents.native_approval_batch import read_pending_tool_snapshot_original

    prepared = capabilities.require_case_input_format(saved.origin['input_payload']['case_execution_input'])
    _, native = read_pending_tool_snapshot_original(cur, progress._settings, source, prepared.graph_input, natives)
    waits._require_settled_tool_activity(cur, binding, {p.job.id for p in projected})
    ledger = PostgresFrameworkModelCalls(progress._settings)._snapshot(cur, binding)
    _require(ledger.calls and all(c.phase == 'completed' and c.settled_at is not None for c in ledger.calls),
        "Controlled generation requires its settled original model calls")
    budget = capture_model_budget_material(binding, ledger)
    approvals = []
    for item in projected:
        cur.execute(f"SELECT * FROM {progress._settings.database.postgres_approval_table} WHERE id=%s FOR SHARE", (item.approval.id,))
        approvals.append(ToolApprovalRequest.model_validate(cur.fetchone()))
    materials, state = _projection(progress, cur, saved, parent, material, native, natives, approvals, event_log, budget)
    references = _events(cur, progress._settings, binding, event_log)
    cur.execute('SELECT clock_timestamp() AS now')
    values = TypeAdapter(Any).dump_python(dict(schema_version=2, scope='controlled_case_approval_generation_material_only',
        binding=binding, origin_task_id=saved.origin['id'], task_id=task.id, attempt_id=task.attempt_id,
        owner_epoch=task.runtime_owner.owner_epoch, parent_state_sha256=parent.asset_sha256,
        admission=saved.admission, decision_receipt=plan.receipt, natives=natives,
        approvals=approvals, batch=[dict(approval_id=p.approval.id, tool_job_id=p.job.id, interrupt_id=p.link.interrupt_id,
            link_sha256=approval_value_hash(p.link.model_dump(mode='json')),
            native_sha256=approval_value_hash(p.link.model_dump(mode='json', include=set(NativeToolInterrupt.model_fields))))
            for p in sorted(projected, key=lambda p: p.approval.id)],
        native_messages=serialize_messages(native.values.get('messages', [])), tool_materials=materials,
        root_model_budget=budget, model_ledger_sha256=approval_value_hash(ledger.model_dump(mode='json')),
        hygiene_metadata=parent.hygiene_metadata, event_references=references, state=state,
        retained_at=cur.fetchone()['now']), mode='json')
    return ControlledCaseApprovalGenerationAsset(**values, asset_sha256=approval_value_hash(values))


def validate_generation(progress, cur, saved, parent, asset, material, source, capabilities):
    waits, binding = progress._continuations._submission._waits, asset.binding
    prepared = capabilities.require_case_input_format(saved.origin['input_payload']['case_execution_input'])
    snapshots = require_historical_tool_interrupts_original(cur, progress._settings, source, prepared.graph_input, asset.natives)
    _require(len(snapshots) == 1, "Controlled generation requires one original direct native root")
    native = next(iter(snapshots.values()))
    _require(serialize_messages(native.values.get('messages', [])) == asset.native_messages,
        "Controlled generation changed its original native messages")
    natives = waits._batch_original(cur, binding, saved.wait, capabilities,
        project_id=saved.origin['project_id'], batch_entries=asset.batch)
    _require({n.interrupt_id: n for n in natives} == {n.interrupt_id: n for n in asset.natives},
        "Controlled generation changed its original complete batch")
    snapshot = waits.require_ledger_original_in_transaction(cur, binding, saved.origin,
        asset.model_ledger_sha256, saved.wait.submission_sha256, asset.retained_at, capabilities)
    _require(capture_model_budget_material(binding, snapshot) == asset.root_model_budget,
        "Controlled generation changed its original budget material")
    materials, state = _projection(progress, cur, saved, parent, material, native, asset.natives, asset.approvals,
        asset.state['event_log'], asset.root_model_budget, retained_materials=asset.tool_materials)
    _require(tuple(materials) == asset.tool_materials, "Controlled generation changed its original tool materials")
    return state
