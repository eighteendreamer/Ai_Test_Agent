"""Paused source reads bind domain originals without granting continuation."""
from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.application.models.framework_model_budget_projection import capture_model_budget_material
from src.runtime import framework_message_pending_reader as reader
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests.test_framework_graph_input_asset import prepared_graph_input
from tests.test_framework_model_budget_projection import original_budget


@pytest.mark.parametrize("drift", [None, "missing", "cycle", "off_branch", "reordered",
    "missing_task", "extra_ai", "duplicate_task", "same_position", "foreign_namespace"])
def test_child_model_history_uses_native_ancestors_and_exact_ai_sequence(drift):
    from langchain_core.messages import AIMessage, ToolMessage

    first = AIMessage(id="first", content="read")
    last = AIMessage(id="last", content="pause")
    messages = [first, ToolMessage(content="ok", tool_call_id="read"), last]
    # Deliberately reverse task IDs and input order relative to the actual path.
    parents = {"head": "a", "a": "between", "between": "z", "z": None, "fork": "z"}
    writes = [("child", "a", "task-a", [last]), ("child", "z", "task-z", [first])]
    if drift == "missing":
        del parents["between"]
    elif drift == "cycle":
        parents["z"] = "head"
    elif drift == "off_branch":
        writes[0] = ("child", "fork", "task-a", [last])
    elif drift == "reordered":
        messages.reverse()
    elif drift == "missing_task":
        writes.pop()
    elif drift == "extra_ai":
        messages.insert(0, AIMessage(id="unproved", content="extra"))
    elif drift == "duplicate_task":
        writes.append(("child", "between", "task-z", [first]))
    elif drift == "same_position":
        writes[0] = ("child", "z", "task-a", [last])
    elif drift == "foreign_namespace":
        writes[0] = ("other", "a", "task-a", [last])

    def history():
        return reader._child_model_history("child", "head", parents, writes,
            {"task-a", "task-z"}, messages)

    if drift is None:
        assert list(history().items()) == [("task-z", [first]), ("task-a", [last])]
    else:
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            history()


@pytest.fixture
def paused_domain(monkeypatch):
    binding, budget = original_budget()
    budget = budget.model_copy(update={"calls": [budget.calls[-1]]}, deep=True)
    source = RuntimeCheckpointSource(binding=binding, task_id="domain-task",
        attempt_id="domain-attempt", owner_epoch=1, worker_id="domain-worker")
    original = prepared_graph_input(binding, "domain-trace")
    prefix = SimpleNamespace(root_model_budget_material=capture_model_budget_material(binding, budget),
        schema_version=2, model_dump=lambda mode="json": {"prefix": "paused"})
    native = SimpleNamespace(snapshot=SimpleNamespace(values={"messages": []}),
        proof=SimpleNamespace(model_dump=lambda mode="json": {"checkpoint_id": "root"}))
    paused = reader.FrameworkPausedSubagentOriginalRead(root_native_read=native,
        child_pending=SimpleNamespace(snapshot=SimpleNamespace(values={"messages": []}),
            checkpoint_id="child", checkpoint_sha256="c" * 64,
            snapshot_sha256="s" * 64, pending_writes_sha256="w" * 64),
        checkpoint_event_prefix=prefix, event_log=(), event_references=(),
        subagent_events=(), original_sha256="a" * 64, source=source)
    current = [original, source, None, [], "m" * 64, "j" * 64, "stage-source", (), budget]
    artifact_reads = []
    outputs = {}

    def artifacts(_cur, _settings, jobs, **kwargs):
        artifact_reads.append((tuple(jobs), kwargs))
        return outputs, "a" * 64, "e" * 64

    monkeypatch.setattr(reader, "read_message_originals", lambda *_args, **_kwargs: current)
    monkeypatch.setattr(reader, "read_paused_subagent_pending_original", lambda *_args: paused)
    monkeypatch.setattr(reader, "read_projected_job_outputs", artifacts)
    return SimpleNamespace(binding=binding, budget=budget, paused=paused, current=current,
        artifact_reads=artifact_reads, outputs=outputs, tasks=SimpleNamespace(_settings=object()))


def read_domain(h):
    return reader._assemble_paused_subagent_domain(object(), h.tasks, h.binding, h.paused.source.task_id,
        h.current, h.paused.root_native_read, h.paused.child_pending)


def test_paused_main_reader_keeps_domain_originals_and_verifies_objects(paused_domain):
    h = paused_domain
    result = read_domain(h)
    assert result.execution_authority is False
    assert result.domain_originals["graph_input_sha256"] == h.current[0].asset_sha256
    assert result.domain_originals["stage_source_sha256"] == "stage-source"
    assert result.domain_originals["model_budget"] == h.budget.model_dump(mode="json")
    assert result.domain_originals["tool_jobs"] == []
    assert result.domain_originals["tool_materials"] == []
    assert result.domain_originals["tool_artifacts_sha256"] == "a" * 64
    assert result.domain_originals["tool_external_objects_sha256"] == "e" * 64
    assert h.artifact_reads == [((), {"include_artifact_digest": True, "verify_external_objects": True})]
    assert result.original_sha256 == reader.pending_recovery_sha256(result, version=8)
    for key in result.domain_originals:
        changed = deepcopy(result)
        changed.domain_originals[key] = {"changed": True}
        assert reader.pending_recovery_sha256(changed, version=8) != result.original_sha256, key
    assert h.paused.original_sha256 == "a" * 64


@pytest.mark.parametrize("changed", ["unsettled_model", "prefix_budget", "unsettled_job", "unrepresented_job"])
def test_paused_domain_rejects_unresolved_or_unrepresented_effects(paused_domain, changed):
    h = paused_domain
    if changed == "unsettled_model":
        h.budget.calls[0] = h.budget.calls[0].model_copy(update={"phase": "unknown"})
    elif changed == "prefix_budget":
        h.budget.calls.clear()
    else:
        h.current[3].append(SimpleNamespace(id="unrepresented-job",
            status=SimpleNamespace(value="running" if changed == "unsettled_job" else "completed"),
            completed_at=None if changed == "unsettled_job" else "2026-12-10"))
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        read_domain(h)


def attach_tool(h, *, ordinal, namespace, messages):
    from datetime import datetime
    from langchain_core.messages import AIMessage, ToolMessage
    from src.application.context.transcript_hygiene_service import TranscriptHygieneService
    from src.application.runtime.tool_messages import build_chat_tool_messages
    from src.schemas.framework_approval import FrameworkToolCallIdentity, framework_tool_call_id
    from src.schemas.framework_tool_projection import FrameworkToolProjection, TOOL_PROJECTION_KEY
    from src.schemas.tool_job import ToolJobRecord
    from src.schemas.tool_runtime import ToolExecutionRecord

    source = FrameworkToolCallIdentity(checkpoint_namespace=namespace,
        source_message_id=f"source-{ordinal}", tool_call_id=f"call-{ordinal}",
        tool_name="inspect_value", arguments={"value": ordinal})
    now = datetime(2026, 12, 10)
    record = ToolExecutionRecord(call_id=framework_tool_call_id(h.binding, source),
        job_id=f"job-{ordinal}", tool_key="inspect_value", tool_name="Inspect", status="completed",
        input=source.arguments, output={"value": ordinal}, summary="evidence",
        trace_id="trace", started_at=now, completed_at=now)
    display, = build_chat_tool_messages(h.binding.turn_id, [record.model_dump(mode="python")],
        binding_id=h.binding.binding_id,
        hygiene_metadata=TranscriptHygieneService().tool_message_metadata())
    display.metadata["ordinal"] = ordinal
    material = FrameworkToolProjection.capture(binding=h.binding, source=source,
        record=record, message=display, model_content="evidence",
        runtime_message={"role": "tool", "tool_call_id": record.call_id,
            "name": record.tool_key, "content": "evidence"})
    job = ToolJobRecord(id=record.job_id, session_id=h.binding.session_id, turn_id=h.binding.turn_id,
        trace_id=record.trace_id, call_id=record.call_id, tool_key=record.tool_key, tool_name=record.tool_name,
        status=record.status, input_payload=record.input, output_payload=record.output,
        summary=record.summary, started_at=now, completed_at=now, created_at=now, updated_at=now,
        metadata={"framework_binding_id": h.binding.binding_id})
    h.current[3].append(job)
    h.outputs[job.id] = job.output_payload
    messages.extend([AIMessage(id=source.source_message_id, content="", tool_calls=[
        {"name": source.tool_name, "args": source.arguments, "id": source.tool_call_id}]),
        ToolMessage(name=source.tool_name, tool_call_id=source.tool_call_id, content="evidence",
            artifact={TOOL_PROJECTION_KEY: material.model_dump(mode="json")})])
    return job


def test_paused_domain_verifies_parent_and_child_with_one_global_ordinal_sequence(paused_domain):
    h = paused_domain
    root_messages = h.paused.root_native_read.snapshot.values["messages"]
    child_messages = h.paused.child_pending.snapshot.values["messages"]
    root = attach_tool(h, ordinal=1, namespace="", messages=root_messages)
    child = attach_tool(h, ordinal=2, namespace="tools:parent-task", messages=child_messages)
    result = read_domain(h)
    assert [item["id"] for item in result.domain_originals["tool_jobs"]] == [root.id, child.id]
    assert [item["message"]["metadata"]["ordinal"]
        for item in result.domain_originals["tool_materials"]] == [1, 2]
    child_messages.clear()
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unprepared business tool"):
        read_domain(h)


def test_completed_child_jobs_share_the_paused_turn_ordinals(paused_domain, monkeypatch):
    from dataclasses import replace
    from langgraph.types import StateSnapshot
    from src.application.deep_agents.native_pending import NativeCompletedSubagentRead

    h = paused_domain
    earlier = NativeCompletedSubagentRead(checkpoint_namespace="tools:earlier", subagent_type="research",
        checkpoint_id="terminal", tool_call_id="first", root_write_checkpoint_id="parent",
        checkpoint_sha256="a" * 64, pending_writes_sha256="b" * 64,
        snapshot=StateSnapshot(values={"messages": []}, next=(), config={}, metadata={}, created_at=None,
            parent_config=None, tasks=(), interrupts=()))
    h.paused = replace(h.paused, completed_children=(earlier,))
    monkeypatch.setattr(reader, "read_paused_subagent_pending_original", lambda *_args: h.paused)
    attach_tool(h, ordinal=1, namespace="", messages=h.paused.root_native_read.snapshot.values["messages"])
    attach_tool(h, ordinal=2, namespace=earlier.checkpoint_namespace, messages=earlier.snapshot.values["messages"])
    attach_tool(h, ordinal=3, namespace="tools:current", messages=h.paused.child_pending.snapshot.values["messages"])
    result = read_domain(h)
    assert [item["message"]["metadata"]["ordinal"]
        for item in result.domain_originals["tool_materials"]] == [1, 2, 3]
    earlier.snapshot.values["messages"].clear()
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="unprepared business tool"):
        read_domain(h)


@pytest.mark.parametrize("changed", ["domain", "native"])
def test_paused_domain_rechecks_originals_after_object_io(paused_domain, monkeypatch, changed):
    h = paused_domain

    def changed_artifacts(*_args, **_kwargs):
        if changed == "domain":
            monkeypatch.setattr(reader, "read_message_originals", lambda *_a, **_kw:
                [*h.current[:6], "changed-stage", *h.current[7:]])
        else:
            from dataclasses import replace
            monkeypatch.setattr(reader, "read_paused_subagent_pending_original", lambda *_args:
                replace(h.paused, original_sha256="b" * 64))
        return {}, "a" * 64, "e" * 64

    monkeypatch.setattr(reader, "read_projected_job_outputs", changed_artifacts)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="changed while verifying external effects"):
        read_domain(h)
