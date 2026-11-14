from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from src.schemas.session import ToolApprovalRequest
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config, start


def test_final_checkpoint_only_snapshot_is_rejected_before_restore():
    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        FrameworkBackupClosure,
        assert_backup_closure_complete,
    )

    closure = FrameworkBackupClosure(
        binding_fingerprint="a" * 64,
        session_id="session-1",
        thread_id="thread-1",
        checkpoint_schema="checkpoint_schema",
        latest_checkpoint_id="terminal",
        latest_checkpoint_namespace="root",
        latest_parent_checkpoint_id="root",
        checkpoint_ids=("terminal",),
        delta_checkpoint_ids=("terminal",),
        application_identities={"session": ("session-1",), "approval": ("approval-1",)},
    )

    with pytest.raises(BackupClosureError, match="ancestor"):
        assert_backup_closure_complete(closure)


@pytest.mark.asyncio
async def test_live_capture_keeps_approval_and_delta_ancestor_closure(checkpoint_harness):
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = checkpoint_harness
    await start(h)
    approval = ToolApprovalRequest(
        id=f"backup-approval-{uuid4().hex}",
        session_id=h.session_id,
        tool_key="inspect_value",
        tool_name="Inspect value",
        reason="backup closure fixture",
        created_at=datetime.now(timezone.utc),
        metadata={"turn_id": h.binding.turn_id, "call_id": "backup-call"},
    )
    await h.store.save_approval(h.session_id, approval)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        root = empty_checkpoint()
        root["channel_values"] = {"events": []}
        root["channel_versions"] = {"events": 1}
        root_config = await saver.aput(config(h), root, {"source": "loop", "step": 0}, {"events": 1})
        await saver.aput_writes(root_config, [("events", ["root"])], "root-task", "root")
        terminal = empty_checkpoint()
        terminal["channel_values"] = {"events": ["root", "terminal"]}
        terminal["channel_versions"] = {"events": 2}
        terminal_config = await saver.aput(root_config, terminal, {"source": "loop", "step": 1}, {"events": 2})
        await saver.aput_writes(terminal_config, [("events", ["terminal"])], "terminal-task", "terminal")

    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(
        h.settings,
        source=source,
        checkpoint_config=terminal_config,
    )

    assert closure.latest_checkpoint_id == terminal_config["configurable"]["checkpoint_id"]
    assert set(closure.checkpoint_ids) == {
        root_config["configurable"]["checkpoint_id"],
        terminal_config["configurable"]["checkpoint_id"],
    }
    assert set(closure.delta_checkpoint_ids) == set(closure.checkpoint_ids)
    assert closure.application_identities["session"] == (h.session_id,)
    assert approval.id in closure.application_identities["approval"]
    assert closure.application_identities["task"] == (h.owner.id,)
    assert h.owner.attempt_id in closure.application_identities["attempt"]


@pytest.mark.asyncio
async def test_actual_official_delta_graph_does_not_require_a_blob_for_each_version(checkpoint_harness):
    from langgraph.graph import StateGraph, START, END
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_framework_checkpoint_fencing import DeltaState

    h = checkpoint_harness
    await start(h)
    builder = StateGraph(DeltaState)
    builder.add_node("append", lambda state: {"events": ["node"]})
    builder.add_edge(START, "append")
    builder.add_edge("append", END)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        graph = builder.compile(checkpointer=saver)
        returned = await graph.ainvoke({"events": ["input"]}, config(h), durability="sync")
        saved = await graph.aget_state(config(h))
        assert saved.values == returned == {"events": ["input", "node"]}
        history = await saver.aget_delta_channel_history(config=saved.config, channels=["events"])
        assert history["events"]["writes"]
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(h.settings, source=source, checkpoint_config=saved.config)
    assert closure.latest_checkpoint_id == saved.config["configurable"]["checkpoint_id"]
    assert len(closure.checkpoint_ids) > 1 and closure.checkpoint_write_keys
