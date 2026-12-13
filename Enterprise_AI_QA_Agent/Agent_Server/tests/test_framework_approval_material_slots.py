"""Real approval originals distinguish a frozen waiting slot from applied siblings."""
from copy import deepcopy

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_tool_materials import read_prepared_approval_materials
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.test_framework_approval_result_reconstruction import (
    harness, checkpoint_harness, projection_harness, fresh_runtime_harness,
    prepared_approval_runtime, approval_asset_gap, read_original,
)
from tests.test_framework_approval_continuation import service


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_asset_gap", ["approved", "denied"], indirect=True)
async def test_original_approval_waiting_slot_and_applied_sibling_keep_distinct_contracts(approval_asset_gap, monkeypatch):
    h = approval_asset_gap
    stage = h.stages.get(h.initial_task_id, h.session_id)
    preparations = stage.source_manifest["approval_graph_inputs"]
    initial = preparations[h.a.id]["graph_input_asset"]["runtime_preparation"]["initial_state"]
    records = initial["tool_results"]
    current, = [item for item in records if item["approval_id"] == h.proposals["A"].approval.id]
    sibling, = [item for item in records if item["approval_id"] == h.proposals["B"].approval.id]
    assert current["status"] == "waiting_approval" and sibling["status"] in {"completed", "denied"}
    result = await read_original(h, monkeypatch)
    assert result.runtime_result.model_dump(mode="json") == h.oracle.model_dump(mode="json")
    assert result.verification_results == h.verification_oracle
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="prepared slots"):
            read_prepared_approval_materials(cur, h.binding, preparations, records, continuation=service(h))
    for target, field in ((current, "summary"), (current, "output"), (current, "input"),
                          (current, "started_at"), (sibling, "summary"), (sibling, "output")):
        changed = deepcopy(records)
        edited = next(item for item in changed if item["call_id"] == target["call_id"])
        edited[field] = ("2026-01-01T00:00:00Z" if field == "started_at"
                         else {"changed": True} if field in {"input", "output"} else "changed")
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="prepared slots"):
                read_prepared_approval_materials(cur, h.binding, preparations, changed,
                    continuation=service(h), pending_approval_id=h.proposals["A"].approval.id)
