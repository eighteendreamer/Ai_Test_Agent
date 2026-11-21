"""Reader-first rule selection keeps historical Verification facts immutable."""
from copy import deepcopy

import pytest

from src.application.testing.verification_service import VerificationService
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_graph_input import parse_graph_input_asset
from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY
from tests.test_framework_graph_input_asset import prepared_graph_input
from tests.test_runtime_binding_persistence import make_binding


def rehash(value, key="sha256"):
    value[key] = approval_value_hash({name: item for name, item in value.items() if name != key})
    return value


def graph(*, version=2, binding=None, trace_id="trace-1"):
    original = prepared_graph_input(binding or make_binding("session-1", "turn-1"), trace_id)
    raw = original.model_dump(mode="json")
    preparation = VerificationService.prepare_projection(original.runtime_preparation.identity, trace_id=trace_id)
    preparation.update(schema_version=version, rules_version=version)
    rehash(preparation)
    raw["runtime_preparation"]["initial_state"]["context_bundle"][VERIFICATION_PREPARATION_KEY] = preparation
    raw["feature_flags"]["verification_projection_version"] = version
    return rehash(raw, "asset_sha256")


def read_preparation(value):
    from src.schemas.framework_verification_projection import parse_verification_preparation

    return parse_verification_preparation(value)


def test_reader_round_trips_both_rule_formats_without_upgrading_history():
    for version in (1, 2):
        raw = graph(version=version)
        preparation = raw["runtime_preparation"]["initial_state"]["context_bundle"][VERIFICATION_PREPARATION_KEY]
        before = deepcopy(preparation)
        assert read_preparation(preparation).model_dump(mode="json") == before
        assert parse_graph_input_asset(raw).model_dump(mode="json") == raw
        assert parse_graph_input_asset(raw).required_message_stage_version == (19 if version == 1 else 31)
        assert preparation == before


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("schema_version", 3), ("rules_version", True),
    ("rules_version", 1), ("rules_version", 3), ("scope", "verification_verdict"),
    ("sha256", "0" * 64), ("future", "unknown material"),
])
def test_v2_preparation_rejects_unknown_or_mismatched_rules_instead_of_falling_back(field, value):
    preparation = graph()["runtime_preparation"]["initial_state"]["context_bundle"][VERIFICATION_PREPARATION_KEY]
    preparation[field] = value
    if field != "sha256":
        rehash(preparation)
    with pytest.raises(ValueError):
        read_preparation(preparation)


@pytest.mark.parametrize("drift", ["flag", "preparation", "missing", "bool-flag"])
def test_graph_rules_require_the_exact_matching_format_marker(drift):
    raw = graph()
    context = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    if drift == "flag":
        raw["feature_flags"]["verification_projection_version"] = 1
    elif drift == "bool-flag":
        raw["feature_flags"]["verification_projection_version"] = True
    elif drift == "missing":
        raw["feature_flags"].pop("verification_projection_version")
    else:
        preparation = context[VERIFICATION_PREPARATION_KEY]
        preparation.update(schema_version=1, rules_version=1)
        rehash(preparation)
    rehash(raw, "asset_sha256")
    with pytest.raises(ValueError):
        parse_graph_input_asset(raw)


def test_old_message_capability_defers_v2_before_reading_its_graph():
    raw = graph()
    original = parse_graph_input_asset(raw)
    stage = dict(schema_version=31, task_id="task", binding_id="binding", input_sha256="a" * 64,
        user_message_id="message", phase="runtime_submitted", source_manifest={"graph_input_asset": raw},
        created_at="2026-11-21T00:00:00Z", updated_at="2026-11-21T00:00:00Z")
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=30).require_message_stage_format(stage)
    assert FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(stage).schema_version == 31
    assert original.required_message_stage_version == 31


def test_v2_rules_do_not_promote_runner_claims_without_native_matrix_material():
    raw = graph()
    context = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    result, = VerificationService().build_results(session_id="session-1", turn_id="turn-1",
        trace_id="trace-1", context_bundle=context, tool_results=[{
            "call_id": "original", "tool_key": "compatibility-test-runner",
            "output": {"runner_summary": {"total": 1, "completed": 1}},
        }])
    assert result.status.value == "not_run" and result.assertion_count == 0
    assert result.metadata["rules_version"] == 2
    assert result.metadata["adjudication_status"] == "not_assessed"
    assert result.metadata["execution_authority"] is False


@pytest.mark.asyncio
async def test_formal_v5_reader_preserves_v4_and_checks_declared_capability(full_input):
    from src.schemas.controlled_case_task_input import parse_controlled_case_task_input

    raw = full_input.asset.model_dump(mode="json")
    before = deepcopy(raw)
    assert raw["schema_version"] == 4
    assert parse_controlled_case_task_input(raw).model_dump(mode="json") == before
    raw["schema_version"] = 5
    preparation = raw["verification_preparation"]
    preparation.update(schema_version=2, rules_version=2)
    rehash(preparation)
    raw["runtime_preparation"]["initial_state"]["context_bundle"][VERIFICATION_PREPARATION_KEY] = deepcopy(preparation)
    rehash(raw, "asset_sha256")
    assert parse_controlled_case_task_input(raw).model_dump(mode="json") == raw
    with pytest.raises(TaskDeferred, match="framework_case_input_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, controlled_case_input_max_version=4).require_case_input_format(raw)
    assert FrameworkWorkerCapabilities("a" * 64, True).require_case_input_format(raw).schema_version == 5
    assert full_input.asset.model_dump(mode="json") == before
    raw["schema_version"] = 4
    rehash(raw, "asset_sha256")
    with pytest.raises(ValueError):
        parse_controlled_case_task_input(raw)


@pytest.mark.asyncio
async def test_original_pg_stage_records_v2_and_old_worker_defers_without_claim_or_model(admission):
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest, validate_message_stage
    from src.schemas.session import ExecutionRequest
    from tests.test_framework_message_stages import selected
    from tests.test_framework_model_reader_admission import database_state, deliver, dispatcher

    h = admission
    task = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(task.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list()))
    await stages.freeze_execution(task.runtime_owner, ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=task.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding))
    await stages.submit_runtime(task.runtime_owner)
    asset = parse_graph_input_asset(graph(binding=h.binding, trace_id=task.trace_id))
    saved = await stages.record_graph_input(task.runtime_owner, asset)
    assert saved.schema_version == 31
    assert await stages.record_graph_input(task.runtime_owner, asset) == saved
    downgraded = saved.model_dump(mode="json")
    downgraded["schema_version"] = 30
    with pytest.raises(RuntimeError, match="compatible message stage"):
        validate_message_stage(downgraded)
    assert await h.store.renew_turn_execution(h.session_id, task.lease_token, 0)
    before = database_state(h)
    old = FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True, message_stage_max_version=30)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        await deliver(h, dispatcher(h, old))
    assert database_state(h) == before and h.executions == h.runtime.calls == []
    assert (await h.tasks.get(task.id)).attempt_no == task.attempt_no


@pytest.mark.asyncio
async def test_original_pg_formal_input_defers_old_worker_without_consuming_first_attempt(full_input):
    from src.schemas.controlled_case_task_input import parse_controlled_case_task_input
    from tests.test_controlled_case_admission import submit, database_digest
    from tests.test_controlled_case_execution_lease import claim, delivery

    s = full_input.s
    raw = full_input.asset.model_dump(mode="json")
    raw["schema_version"] = 5
    raw["verification_preparation"].update(schema_version=2, rules_version=2)
    rehash(raw["verification_preparation"])
    raw["runtime_preparation"]["initial_state"]["context_bundle"][VERIFICATION_PREPARATION_KEY] = deepcopy(
        raw["verification_preparation"])
    rehash(raw, "asset_sha256")
    asset = parse_controlled_case_task_input(raw)
    command = s.command.model_copy(update={"case_execution_input": asset})
    receipt = await submit(s, command)
    assert receipt.attempt_no == 0
    old = FrameworkWorkerCapabilities(s.binding.dependency_lock_sha256, True,
        controlled_case_available=True, controlled_case_input_max_version=4)
    before = database_digest(s)
    with pytest.raises(TaskDeferred, match="framework_case_input_format_unavailable"):
        await claim(s, delivery(s), caps=old)
    assert database_digest(s) == before
    task = await s.h.tasks.get(receipt.id)
    assert task.attempt_no == 0 and task.status == "queued"
    assert (await s.calls.snapshot(s.binding)).calls == []


# Reuse the actual formal PG preparation; no synthetic future RunItem writes.
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_runtime import full_input
from tests.test_framework_model_admission import admission
