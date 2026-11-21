"""Public Verification consumes the original frozen query, preserving v1 history."""
from copy import deepcopy
from datetime import datetime
import json
from pathlib import Path

import pytest

from src.application.runtime.case_action_binding import _digest
from src.application.testing.verification_service import VerificationService
from src.schemas.case_execution import AgentCaseExecutionContext
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_graph_input import FrameworkProjectionIdentity
from tests.test_runtime_binding_persistence import make_binding


def source(index=0, version=2):
    data = json.loads((Path(__file__).parent / "fixtures/compatibility/formal_browser_verification_records.json")
        .read_text(encoding="utf-8"))[index]
    formal = AgentCaseExecutionContext.model_validate(data["context"])
    assert _digest(formal.execution_json()) == data["context_sha256"]
    binding = make_binding(data["session_id"], data["turn_id"])
    identity = FrameworkProjectionIdentity(binding=binding, assistant_message_id="rule-fixture-assistant",
        snapshot_id="rule-fixture-snapshot", snapshot_version=1, snapshot_created_at=datetime(2026, 11, 21))
    preparation = VerificationService.prepare_projection(identity, trace_id=data["trace_id"])
    preparation.update(schema_version=version, rules_version=version)
    preparation["sha256"] = approval_value_hash({key: value for key, value in preparation.items() if key != "sha256"})
    return data, dict(session_id=data["session_id"], turn_id=data["turn_id"], trace_id=data["trace_id"],
        tool_results=data["records"], context_bundle={**formal.runtime_context(),
            "attempt_id": data["attempt_id"], "case_execution_managed": True,
            "runtime_binding": binding.model_dump(mode="json"),
            "framework_verification_preparation": preparation})


@pytest.mark.parametrize("index", [0, 1])
def test_v2_projects_captured_native_query_by_the_same_matrix_as_report_and_formal_case(index, monkeypatch):
    from src.application.testing import verification_service as module

    data, arguments = source(index)
    before = deepcopy(arguments)
    matrix = data["records"][1]["output"]["matrix_adjudication"]

    def forbidden(*args, **kwargs):
        raise AssertionError("A prepared Verification must not allocate a new clock, identity or rule registry")

    monkeypatch.setattr(module, "uuid4", forbidden)
    monkeypatch.setattr(module, "datetime", type("NoClock", (), {"utcnow": staticmethod(forbidden)}))
    monkeypatch.setattr(module, "get_profile_registry", forbidden)
    service = VerificationService()
    dispatch, query = service.build_results(**arguments)
    assert dispatch.status.value == "not_run" and dispatch.assertion_count == 0
    assert query.status.value == data["expected_status"] == matrix["status"]
    assert (query.assertion_count, query.passed_count, query.failed_count) == (
        matrix["assertion_count"], matrix["passed_count"], matrix["failed_count"])
    assert query.metadata["matrix_adjudication"] == matrix
    assert query.metadata["origin_tool_job_id"] == data["records"][0]["job_id"]
    assert query.metadata["rules_version"] == 2 and query.metadata["execution_authority"] is False
    assert query.created_at == datetime.fromisoformat(data["records"][1]["completed_at"])
    assert any(evidence.source_id == data["records"][1]["job_id"] for evidence in query.evidence)
    assert service.build_results(**arguments) == [dispatch, query]
    reverse = {**arguments, "tool_results": list(reversed(arguments["tool_results"]))}
    assert service.build_results(**reverse) == [query, dispatch]
    assert arguments == before


@pytest.mark.parametrize("index", [0, 1])
def test_v1_captured_history_remains_unassessed_with_its_original_identity_and_time(index):
    data, arguments = source(index, version=1)
    before = deepcopy(arguments)
    service = VerificationService()
    results = service.build_results(**arguments)
    assert len(results) == 2 and all(result.status.value == "not_run" for result in results)
    assert all((result.assertion_count, result.passed_count, result.failed_count) == (0, 0, 0) for result in results)
    assert all(result.metadata == {"tool_key": "compatibility-test-runner",
        "phase": record["output"]["phase"], "adjudication_status": "not_assessed",
        "reason_code": "runner_matrix_not_assessed"} for record, result in zip(data["records"], results))
    assert service.build_results(**arguments) == results and arguments == before


@pytest.mark.parametrize("drift", [
    "missing-origin", "foreign-origin", "dispatch", "plan", "selection", "case-context",
    "query-scope", "query-authority", "query-action", "matrix-count", "matrix-check",
    "matrix-plan", "matrix-selection", "task-origin", "call-identity",
])
def test_v2_refuses_changed_original_query_sources_instead_of_publishing_a_verdict(drift):
    data, arguments = source()
    dispatch, query = arguments["tool_results"]
    if drift == "missing-origin":
        arguments["tool_results"] = [query]
    elif drift == "foreign-origin":
        query["input"]["origin_tool_job_id"] = "foreign-dispatch"
    elif drift == "dispatch":
        query["input"]["dispatch_id"] = "foreign-dispatch"
    elif drift == "plan":
        dispatch["input"]["plan"]["product"]["name"] = "Changed frozen product"
    elif drift == "selection":
        dispatch["input"]["selected_environment_ids"] = None
    elif drift == "case-context":
        arguments["context_bundle"]["case_execution"]["objective"] = "Changed frozen objective"
    elif drift == "query-scope":
        query["output"]["scope"] = "runner_report_observation_only"
    elif drift == "query-authority":
        query["output"]["execution_authority"] = 0
    elif drift == "query-action":
        query["output"]["action"] = "report"
    elif drift == "matrix-count":
        query["output"]["matrix_adjudication"]["passed_count"] = 999
    elif drift == "matrix-check":
        query["output"]["matrix_adjudication"]["cells"][0]["components"]["browser"]["checks"][0]["actual"] = 9000
    elif drift == "matrix-plan":
        query["output"]["matrix_adjudication"]["plan_sha256"] = "0" * 64
    elif drift == "matrix-selection":
        query["output"]["matrix_adjudication"]["selected_environment_ids"] = ["firefox"]
    elif drift == "task-origin":
        dispatch["output"]["runner_queue"]["tasks"][0]["metadata"]["case_action_origin"]["tool_job_id"] = "foreign-job"
    else:
        dispatch["call_id"] = query["call_id"]
    with pytest.raises(ValueError, match="Original compatibility matrix"):
        VerificationService().build_results(**arguments)


def test_v2_never_promotes_a_dispatch_runner_claim_into_a_matrix_verdict():
    data, arguments = source()
    dispatch, query = arguments["tool_results"]
    dispatch["output"]["matrix_adjudication"] = deepcopy(query["output"]["matrix_adjudication"])
    dispatch["output"]["passed"] = True
    dispatch["output"]["runner_summary"] = {"total": 1, "completed": 1, "completion_rate": 100}
    arguments["tool_results"] = [dispatch]
    result, = VerificationService().build_results(**arguments)
    assert result.status.value == "not_run" and result.assertion_count == 0
    assert result.metadata["adjudication_status"] == "not_assessed"
    assert result.metadata["rules_version"] == 2


def test_factory_prepares_only_an_explicit_v2_and_keeps_the_legacy_default():
    from src.schemas.framework_verification_projection import parse_verification_preparation

    data, arguments = source()
    binding = make_binding(data["session_id"], data["turn_id"])
    identity = FrameworkProjectionIdentity(binding=binding, assistant_message_id="assistant",
        snapshot_id="snapshot", snapshot_version=1, snapshot_created_at=datetime(2026, 11, 21))
    legacy = VerificationService.prepare_projection(identity, trace_id=data["trace_id"])
    current = VerificationService.prepare_projection(identity, trace_id=data["trace_id"], rules_version=2)
    assert VerificationService.prepare_projection(identity, trace_id=data["trace_id"],
        mode_key="compatibility_testing") == current
    assert VerificationService.prepare_projection(identity, trace_id=data["trace_id"], mode_key="default") == legacy
    assert legacy["schema_version"] == legacy["rules_version"] == 1
    assert current["schema_version"] == current["rules_version"] == 2
    assert parse_verification_preparation(current).model_dump(mode="json") == current
    assert {key: value for key, value in legacy.items() if key not in {"schema_version", "rules_version", "sha256"}} == {
        key: value for key, value in current.items() if key not in {"schema_version", "rules_version", "sha256"}}


@pytest.mark.parametrize("drift", [None, "downgrade", "reserved-time", "capabilities"])
def test_v2_approval_graph_cannot_replace_the_original_verification_rules(drift):
    from src.runtime.framework_message_stages import validate_message_stage
    from tests.test_verification_rules_reader import graph, rehash

    initial = graph()
    approval = deepcopy(initial)
    state = approval["runtime_preparation"]["initial_state"]
    state["event_log"] = [{"type": "turn.resumed",
        "payload": {"approval_id": "approval", "decision_id": "decision", "continue_from_checkpoint": False}}]
    preparation = state["context_bundle"]["framework_verification_preparation"]
    if drift == "downgrade":
        preparation.update(schema_version=1, rules_version=1)
        approval["feature_flags"]["verification_projection_version"] = 1
    elif drift == "reserved-time":
        preparation["reserved_at"] = "2000-01-01T00:00:00"
    elif drift == "capabilities":
        preparation["security_capabilities"] = {}
    rehash(preparation)
    rehash(approval, "asset_sha256")
    binding = initial["runtime_preparation"]["identity"]["binding"]
    from src.schemas.runtime_binding import RuntimeBinding

    manifest = {"binding_fingerprint": RuntimeBinding.model_validate(binding).fingerprint,
        "graph_input_asset": initial, "approval_graph_inputs": {"approval-task": {
            "task_id": "approval-task", "attempt_id": "attempt", "owner_epoch": 1,
            "approval_id": "approval", "decision_id": "decision", "continue_from_checkpoint": False,
            "graph_input_asset": approval}}}
    stage = dict(schema_version=31, task_id="initial-task", binding_id=binding["binding_id"],
        input_sha256="a" * 64, user_message_id="user", phase="runtime_submitted",
        source_manifest=manifest, source_sha256=approval_value_hash(manifest),
        execution_request={}, execution_sha256=approval_value_hash({}),
        created_at="2026-11-21T00:00:00Z", updated_at="2026-11-21T00:00:00Z")
    if drift is None:
        assert validate_message_stage(stage).schema_version == 31
    else:
        with pytest.raises(RuntimeError, match="original Verification"):
            validate_message_stage(stage)
