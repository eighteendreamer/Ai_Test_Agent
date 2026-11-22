"""Identity-only parking references share delivery, never Assessment semantics."""
from copy import deepcopy

import pytest

from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from tests.test_controlled_case_settlement_protocol import command


def reference_wire():
    raw = command().model_dump(mode="json")
    raw["case_settlement_reference"].update(schema_version=2, scope="controlled_case_repark_reference_only")
    return raw


def test_repark_wire_round_trip_has_no_material_or_execution_capability():
    raw = reference_wire()
    before = deepcopy(raw)
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    selected = caps.require_command_format(raw)
    assert selected.model_dump(mode="json") == raw and raw == before
    assert type(selected.case_settlement_reference).__name__ == "ControlledCaseReparkReference"
    assert not caps.controlled_case_repark_admission_available
    assert "case_execution_input" not in raw and "case_execution_reference" not in raw
    with pytest.raises(TaskDeferred):
        caps.require(selected.runtime_binding, operation="case_settle")


@pytest.mark.parametrize("change", [
    {"schema_version": 3}, {"schema_version": True}, {"future_input": "private-wire"},
    {"scope": "future-private-scope"},
])
def test_unknown_repark_reference_defers_before_identity_decoding(change):
    raw = reference_wire()
    raw["case_settlement_reference"].update(change)
    with pytest.raises(TaskDeferred, match="framework_command_format_unavailable") as raised:
        FrameworkWorkerCapabilities.require_command_format(raw)
    assert "private" not in str(raised.value)


@pytest.mark.parametrize("change", [
    {"parent_task_id": "other-B"}, {"task_id": "other-successor"}, {"worker_id": "foreign"},
    {"operation": "message"}, {"payload": {"execute": True}},
])
def test_known_repark_reference_scope_drift_is_not_compatible(change):
    raw = {**reference_wire(), **change}
    with pytest.raises(ValueError):
        FrameworkWorkerCapabilities.require_command_format(raw)
