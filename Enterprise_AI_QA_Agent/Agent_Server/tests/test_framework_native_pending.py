"""Source-only native pending evidence does not authorize ordinary graph replay."""
from copy import deepcopy
import json
import pytest
from src.application.deep_agents.native_terminal import collect_native_terminal
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)

@pytest.mark.asyncio
@pytest.mark.parametrize('root_budget_provider', ['openai_chat_completions'], indirect=True)
async def test_original_nonapproval_pending_checkpoint_is_readable_without_execution(ordinary_pending_message, monkeypatch, tmp_path):
    from src.application.deep_agents.native_pending import collect_native_pending
    h = ordinary_pending_message
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    before = h.pending_stages.get(h.owner.id, h.session_id)
    def forbidden(*args, **kwargs):
        pytest.fail('Native pending evidence attempted execution')
    async with adapter.open_native_reader(h.pending_graph_input, source=h.pending_source) as (graph, saver):
        config = {'configurable': {'thread_id': h.binding.thread_id}}
        monkeypatch.setattr(graph, 'ainvoke', forbidden)
        monkeypatch.setattr(graph, 'astream_events', forbidden)
        original = await graph.aget_state(config, subgraphs=True)
        checkpoint = await saver.aget_tuple(original.config)
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            await collect_native_terminal(graph, saver, config)
        result = await collect_native_pending(graph, saver, config)
        assert result.proof.scope == 'native_graph_pending_only'
        assert result.proof.execution_authority is False
        assert result.proof.binding_fingerprint == h.binding.fingerprint
        assert result.proof.checkpoint_id == original.config['configurable']['checkpoint_id']
        assert result.snapshot == original
        assert result.proof.next_nodes == original.next == ('tools',)
        assert result.proof.task_count == len(original.tasks) == 2
        assert result.proof.pending_write_count == len(checkpoint.pending_writes) == 2
        assert sum(task.result is not None for task in result.snapshot.tasks) == 1
        assert all(task.error is None and not task.interrupts for task in result.snapshot.tasks)
        assert (await collect_native_pending(graph, saver, original.config)) == result
        async def missing(*args, **kwargs):
            return None
        for changed in ("thread", "namespace", "old_head", "terminal", "missing_original"):
            selected = deepcopy(config)
            with monkeypatch.context() as patch:
                if changed == "thread":
                    selected["configurable"]["thread_id"] = "foreign-thread"
                elif changed == "namespace":
                    selected["configurable"]["checkpoint_ns"] = "foreign-namespace"
                elif changed == "old_head":
                    selected["configurable"]["checkpoint_id"] = "historical-checkpoint"
                elif changed == "terminal":
                    async def terminal(*args, **kwargs):
                        return original._replace(next=(), tasks=())
                    patch.setattr(graph, "aget_state", terminal)
                else:
                    patch.setattr(saver, "aget_tuple", missing)
                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                    await collect_native_pending(graph, saver, selected)
        # Unresolved errors/interrupts remain evidence. A pending proof must
        # never classify these observations as a safe execution permission.
        from langgraph.types import Interrupt
        changed_task = original.tasks[-1]._replace(error="unresolved native failure",
            interrupts=(Interrupt(value="unknown operation", id="unknown"),))
        changed_snapshot = original._replace(tasks=(*original.tasks[:-1], changed_task))
        async def unresolved(*args, **kwargs):
            return changed_snapshot
        with monkeypatch.context() as patch:
            patch.setattr(graph, "aget_state", unresolved)
            observed = await collect_native_pending(graph, saver, config)
            assert observed.proof.snapshot_sha256 != result.proof.snapshot_sha256
            assert observed.snapshot.tasks[-1].error == "unresolved native failure"
            assert observed.snapshot.tasks[-1].interrupts == changed_task.interrupts
            assert observed.proof.execution_authority is False
        nested = original._replace(next=(), tasks=())
        nested_snapshot = original._replace(tasks=(original.tasks[0]._replace(state=nested), *original.tasks[1:]))
        async def nested_state(*args, **kwargs):
            return nested_snapshot
        with monkeypatch.context() as patch:
            patch.setattr(graph, "aget_state", nested_state)
            observed = await collect_native_pending(graph, saver, config)
            assert observed.proof.snapshot_sha256 != result.proof.snapshot_sha256
            assert observed.snapshot.tasks[0].state == nested
            assert observed.proof.execution_authority is False
        altered_checkpoint = checkpoint._replace(pending_writes=[*checkpoint.pending_writes,
            (original.tasks[-1].id, "__error__", "unresolved native failure")])
        async def altered_writes(*args, **kwargs):
            # Like the real saver, each read deserializes a fresh checkpoint.
            # SDK pending-write materialization mutates its in-memory copy.
            return deepcopy(altered_checkpoint)
        with monkeypatch.context() as patch:
            patch.setattr(saver, "aget_tuple", altered_writes)
            observed = await collect_native_pending(graph, saver, config)
            assert observed.proof.pending_writes_sha256 != result.proof.pending_writes_sha256
            assert observed.proof.pending_write_count == result.proof.pending_write_count + 1
            assert observed.proof.execution_authority is False
        assert (await collect_native_pending(graph, saver, config)) == result
        assert await saver.aget_tuple(original.config) == checkpoint
    assert h.pending_stages.get(h.owner.id, h.session_id) == before
    assert await h.tasks.get(h.owner.id) == h.expired
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    assert [job.model_dump(mode='json') for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs
    assert 'runtime_result_asset' not in before.source_manifest
    (tmp_path / "pending-reader-evidence.json").write_text(json.dumps({
        "proof": result.proof.model_dump(mode="json"), "source_model_requests": len(h.pending_requests),
        "source_effect_count": len(h.effects), "original_task_status": h.expired.status,
        "original_job_statuses": [job["status"] for job in h.pending_original_jobs],
        "pending_write_channels": [channel for _, channel, _ in checkpoint.pending_writes],
        "no_graph_model_tool_execution_during_read": True,
        "ordinary_continuation_admission_implemented": False}, indent=2), encoding="utf-8")


@pytest.mark.parametrize("changed", ["schema_version", "scope", "execution_authority", "unknown"])
def test_pending_evidence_cannot_be_promoted_or_extended(changed):
    from pydantic import ValidationError
    from src.application.deep_agents.native_pending import NativePendingProof
    value = NativePendingProof(binding_fingerprint="a" * 64, thread_id="thread",
        checkpoint_id="checkpoint", checkpoint_sha256="b" * 64, snapshot_sha256="c" * 64,
        pending_writes_sha256="d" * 64, next_nodes=("tools",), task_count=1,
        pending_write_count=0, serializer="fixture.serde").model_dump(mode="json")
    value[changed] = {"schema_version": 2, "scope": "execution", "execution_authority": True,
        "unknown": {"continuation": True}}[changed]
    with pytest.raises(ValidationError):
        NativePendingProof.model_validate(value)
