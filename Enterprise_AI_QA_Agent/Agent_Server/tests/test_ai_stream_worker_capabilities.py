"""SDK capability gates only execution claims, never immutable source reads."""
from dataclasses import fields, replace
import json
from types import SimpleNamespace

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_approval import approval_value_hash
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness, reviewed_case, workload
from tests.test_ai_stream_controlled_case import formal_source, prepare_ai_input, live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_execution_lease import capabilities, delivery
from tests.test_controlled_case_approval_dispatch import dispatch_caps
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider


def database_facts(s, *, include_tool_jobs=False):
    db = s.h.settings.database
    tables = {s.h.tasks._tasks, s.h.tasks._attempts, s.h.tasks._tasks + "_runtime",
        s.h.tasks._tasks + "_message_stage", db.postgres_session_table, db.postgres_event_table,
        db.postgres_approval_table, db.postgres_task_outbox_table, db.postgres_message_table,
        s.d.runs._run_table, s.d.runs._item_table, s.d.runs._attempt_table, s.d.runs._result_table,
        s.calls.budgets_table, s.calls.calls_table, s.calls.uploads_table}
    if include_tool_jobs:
        assert db.postgres_tool_job_table.startswith("ai_load_job_")
        assert db.postgres_tool_artifact_table.startswith("ai_load_artifact_")
        tables.update((db.postgres_tool_job_table, db.postgres_tool_artifact_table))
    values = {}
    with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
        for table in sorted(tables):
            cur.execute("SELECT to_regclass(%s) AS existing", (table,))
            if cur.fetchone()["existing"] is None:
                values[table] = None
                continue
            cur.execute(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text), '[]'::jsonb) AS rows FROM {table} t")
            values[table] = cur.fetchone()["rows"]
    return approval_value_hash(values)


def surface(*, sdk=True, content=True, tool="performance-test-runner"):
    # Unit-only metadata classification; complete frozen codecs are exercised
    # by the real admitted original below, never replaced by this stand-in.
    properties = {"ai_stream_load_ref": {"type": "object"}} if sdk else {"target_url": {"type": "string"}}
    return SimpleNamespace(graph_input=SimpleNamespace(tool_schemas=[{"type": "function", "function": {
        "name": tool, "parameters": {"type": "object", "properties": properties}}}]),
        context=SimpleNamespace(steps=[SimpleNamespace(phase="case", content_json={"ai_stream_load_plan": {}} if content else {})]))


def test_sdk_execution_capability_is_explicit_and_defaults_off():
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert caps.ai_stream_load_available is False
    with pytest.raises(TaskDeferred, match="framework_ai_stream_load_unavailable"):
        caps.require_case_tool_execution(surface())
    replace(caps, ai_stream_load_available=True).require_case_tool_execution(surface())


@pytest.mark.parametrize("shape", [dict(sdk=False), dict(content=False), dict(tool="api-test-runner")])
def test_http_or_unrelated_case_surface_does_not_require_an_sdk_runner(shape):
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    caps.require_case_tool_execution(surface(**shape))


@pytest.mark.parametrize("parameters", [None, {"properties": None}])
def test_opaque_non_sdk_schema_cannot_be_misclassified_or_break_an_existing_claim(parameters):
    asset = surface()
    asset.graph_input.tool_schemas[0]["function"]["parameters"] = parameters
    FrameworkWorkerCapabilities.from_artifact(deepagents_available=True).require_case_tool_execution(asset)


def test_release_material_inventory_uses_the_original_sdk_and_receipt_schemas():
    from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadReference, ai_stream_performance_material_schemas
    from src.application.performance.ai_stream_metrics import _Load
    from src.modes.performance_testing_mode.plan_state import SLAResult
    from src.schemas.report import ReportHistoryIndexResult
    assert ai_stream_performance_material_schemas() == {"load_plan": AIStreamLoadPlan.model_json_schema(),
        "load_reference": AIStreamLoadReference.model_json_schema(), "history_index_result": ReportHistoryIndexResult.model_json_schema(),
        "load_measurement": _Load.model_json_schema(), "sla_result": SLAResult.model_json_schema()}


def test_current_source_probe_exports_sdk_formats_without_enabling_execution():
    from pathlib import Path
    from src.runtime.framework_release_archive import _probe
    observed = _probe(Path(__file__).resolve().parents[2])
    assert "ai_stream_performance_materials" in observed["formats"]
    assert observed["environment"]["worker_capabilities"]["ai_stream_load_available"] is False


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_worker_without_sdk_port_defers_original_initial_claim_without_mutations(formal_harness, tmp_path, transport):
    with _provider(transport) as (url, sends):
        config = _config(transport, url)
        frozen = workload(formal_harness, config)
        async with reviewed_case(formal_harness, tmp_path, frozen) as formal:
            async with formal_source(formal_harness, formal, config) as s:
                async def prepare_input(models):
                    return await prepare_ai_input(s, tmp_path, models)
                async with execution(s, config, prepare_input=prepare_input, claim_task=False) as h:
                    raw, before = delivery(s), database_facts(s)
                    caps = capabilities()
                    # Reading the same original is not execution permission.
                    assert caps.require_case_input_format(s.asset.model_dump(mode="json")) == s.asset
                    with pytest.raises(TaskDeferred, match="framework_ai_stream_load_unavailable"):
                        await s.h.tasks.claim_controlled_case(raw, worker_id="without-sdk-port", framework_capabilities=caps)
                    assert database_facts(s) == before and sends == []
                    task = await s.h.tasks.claim_controlled_case(raw, worker_id="declared-sdk-capability",
                        framework_capabilities=replace(caps, ai_stream_load_available=True))
                    assert task.status == "claimed" and task.attempt_no == 1
                    assert task.runtime_owner.controlled_case_lease.run_item_execution_attempt_id == s.attempt.id
                    assert sends == [] and await s.d.runs.get_item(s.item.id) == s.item
                    # Controlled physical expiry is an observer action, not a
                    # workload claim. It must stay available without the SDK.
                    await s.h.tasks.begin(task, resource_id="capability-observer", fencing_token=1)
                    assert await s.h.store.renew_turn_execution(s.session.id, task.lease_token, 0)
                    observed = await s.h.tasks.claim_controlled_case(raw, worker_id="without-sdk-observer", framework_capabilities=caps)
                    assert observed.status == "recovery_required" and observed.error_code == "execution_owner_expired"
                    assert observed.attempt_id == task.attempt_id and observed.attempt_no == 1 and sends == []
                    durable = await s.h.tasks.get(task.id)
                    assert observed == durable, [key for key in type(observed).model_fields
                        if getattr(observed, key) != getattr(durable, key)]
                    stable = database_facts(s)
                    assert await s.h.tasks.claim_controlled_case(raw, worker_id="repeat-without-sdk", framework_capabilities=caps) == observed
                    assert database_facts(s) == stable
                    (tmp_path / "sdk-capability-initial.json").write_text(json.dumps({"transport": transport,
                        "unchanged_when_deferred": True, "task_id": task.id, "physical_attempts": task.attempt_no,
                        "input_sha256": s.asset.asset_sha256, "provider_calls": len(sends)}), encoding="utf-8")


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_worker_without_sdk_port_cannot_take_approval_but_current_reader_keeps_original(formal_harness, tmp_path, transport):
    async def check(p):
        old = dispatch_caps()
        original = p.caps.require_case_input_format(p.s.asset.model_dump(mode="json"))
        assert old.require_case_input_format(original.model_dump(mode="json")) == original
        before = database_facts(p.s, include_tool_jobs=True)
        with pytest.raises(TaskDeferred, match="framework_ai_stream_load_unavailable"):
            await p.continuations.claim(p.delivery, worker_id="approval-without-sdk", capabilities=old)
        assert database_facts(p.s, include_tool_jobs=True) == before and len(p.sends) == 1
        (tmp_path / "sdk-capability-approval.json").write_text(json.dumps({"transport": transport,
            "unchanged_when_deferred": True, "input_sha256": original.asset_sha256,
            "graph_calls_before_approval": len(p.sends)}), encoding="utf-8")
    async def read_only(p):
        from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
        from src.runtime.controlled_case_settlement import ControlledCaseSettlements
        caps = replace(p.capabilities, **{field.name: False for field in fields(p.capabilities)
            if field.name == "ai_stream_load_available" or field.name.startswith("controlled_case_") and field.name.endswith("_available")})
        before = database_facts(p.s, include_tool_jobs=True)
        reader = ControlledCaseResultReader(p.s.h.tasks, approval_continuations=p.approval_continuations, capabilities=caps)
        receipt = await ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(p.approval_delivery,
            capabilities=caps, controlled_case_reader=reader)
        assert receipt == p.settlement_receipt and database_facts(p.s, include_tool_jobs=True) == before
        assert len(p.sends) == 5
        (tmp_path / "sdk-capability-read-only.json").write_text(json.dumps({"transport": transport,
            "writers_enabled": False, "sdk_execution_available": caps.ai_stream_load_available,
            "receipt_sha256": receipt.receipt_sha256, "provider_calls": len(p.sends)}), encoding="utf-8")
    await run_formal(formal_harness, tmp_path, transport, "approved", before_approval_claim=check, after_approved=read_only)
