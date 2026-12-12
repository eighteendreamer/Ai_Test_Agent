"""Execution identity against the pinned SDK and its checkpoint write records."""
import asyncio
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import pytest
from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, MessagesState, StateGraph

from src.application.deep_agents.native_interrupts import executing_tool_identity, executing_tool_task
from src.application.model_adapters.tool_adapter import LangChainToolAdapter
from src.application.permissions.permission_service import PermissionService
from src.application.runtime.tool_governance_service import GovernedToolCallContext, ToolGovernanceService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import framework_owner_scope
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.registry.tools import ToolRegistry
from src.schemas.agent import ToolDescriptor
from src.schemas.session import MessageKind, RuntimeMode, SessionMode
from src.schemas.framework_native_task import child_execution_identity_from_native
from src.schemas.tool_runtime import ModelToolCall
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness


class PositionModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


class ObservedMemorySaver(InMemorySaver):
    def __init__(self):
        super().__init__()
        self.observed_writes = []

    def put_writes(self, config, writes, task_id, task_path=""):
        self.observed_writes.append((
            config["configurable"].get("checkpoint_ns", ""), task_id, task_path, list(writes)))
        return super().put_writes(config, writes, task_id, task_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("nested", [False, True])
async def test_executing_position_matches_actual_sdk_checkpoint_writes(nested):
    binding = SimpleNamespace(thread_id="sdk-position-thread", fingerprint="a" * 64)
    positions = []

    async def invoke(descriptor, runtime, arguments):
        identity = executing_tool_identity(binding, runtime, descriptor.key, arguments)
        positions.append(executing_tool_task(binding, runtime, identity))
        return "observed"

    descriptor = ToolDescriptor(key="inspect_value", name="Inspect", category="test",
        description="Read a fixed test value", input_schema={"type": "object",
            "properties": {"value": {"type": "string"}}, "required": ["value"]})
    tools = LangChainToolAdapter().to_governed_tools([descriptor], invoke=invoke)
    saver = ObservedMemorySaver()
    graph = create_deep_agent(model=PositionModel(responses=[
        AIMessage(id="sdk-source", content="", tool_calls=[
            {"name": "inspect_value", "args": {"value": "sample"}, "id": "sdk-call"}]),
        AIMessage(id="sdk-final", content="finished")]), tools=tools, checkpointer=saver)
    if nested:
        parent = StateGraph(MessagesState)
        parent.add_node("review", graph)
        parent.add_edge(START, "review")
        parent.add_edge("review", END)
        graph = parent.compile(checkpointer=saver)
    result = await graph.ainvoke({"messages": [("user", "inspect")]},
        {"configurable": {"thread_id": binding.thread_id}}, durability="sync")
    position, = positions
    writes = [row for row in saver.observed_writes if row[1] == position.graph_task_id
        and any(channel == "messages" and isinstance(value, list)
            and any(isinstance(message, ToolMessage) for message in value) for channel, value in row[3])]
    assert writes, "The captured execution task did not persist its own ToolMessage"
    assert {(row[0], row[2]) for row in writes} == {
        (position.checkpoint_namespace, position.task_path)}
    assert position.source_message_id == "sdk-source" and position.tool_call_id == "sdk-call"
    assert bool(position.checkpoint_namespace) is nested
    child = child_execution_identity_from_native(position,
        thread_id=binding.thread_id, binding_fingerprint=binding.fingerprint)
    assert (child is not None) is nested
    if child:
        assert child.task_path == position.task_path
    assert result["messages"][-1].content == "finished"


@pytest.mark.asyncio
async def test_deepagents_task_subagent_persists_child_tooljob_native_identity(checkpoint_harness):
    """The actual task tool, child agent and governed business tool share one native origin."""
    from deepagents import create_deep_agent
    from deepagents.middleware import SubAgentMiddleware
    from src.application.permissions.permission_service import PermissionPolicyContext
    from src.schemas.framework_approval import framework_tool_call_id
    from src.schemas.framework_native_task import child_execution_identity_from_metadata
    from tests.test_framework_checkpoint_fencing import start

    h = checkpoint_harness
    suffix = uuid4().hex[:10]
    h.settings.database.postgres_tool_job_table = f"nested_job_{suffix}"
    h.settings.database.postgres_tool_artifact_table = f"nested_artifact_{suffix}"
    store = PostgresToolJobStore(h.settings)
    try:
        await store.initialize()
        await start(h)
        jobs = ToolJobService(store)
        executions = []
        descriptor = ToolDescriptor(key="inspect_value", name="Inspect", category="test",
            description="Inspect a fixed test value", permission_level="safe",
            input_schema={"type": "object", "properties": {"value": {"type": "string"}},
                "required": ["value"]})
        registry = ToolRegistry()
        registry.register_dynamic(descriptor, "inspect_value")
        runtime = ToolRuntimeService(tool_job_service=jobs)

        async def handle(arguments, context):
            executions.append((arguments, context.tool_job_id))
            return {"status": "completed", "summary": "nested evidence", "value": arguments["value"]}

        runtime._handlers[descriptor.key] = handle
        policy = PermissionPolicyContext(session_mode=SessionMode.normal, runtime_mode=RuntimeMode.interactive,
            selected_agent_key="coordinator", message_kind=MessageKind.user_input,
            submit_mode="immediate", execution_lane="conversation_turn")
        execution = ToolExecutionContext(session_id=h.session_id, turn_id=h.binding.turn_id,
            trace_id="nested-tool-trace", user_message="delegate inspect",
            normalized_input="delegate inspect", context_bundle={})
        governed_context = GovernedToolCallContext(execution=execution, policy=policy,
            active_mode_key="default", available_tool_keys=frozenset({descriptor.key}))
        governance = ToolGovernanceService(tool_registry=registry, permission_service=PermissionService(),
            tool_runtime_service=runtime, tool_job_service=jobs)
        captured = []

        async def invoke(tool_descriptor, tool_runtime, arguments):
            identity = executing_tool_identity(h.binding, tool_runtime, tool_descriptor.key, arguments)
            native = executing_tool_task(h.binding, tool_runtime, identity)
            call = ModelToolCall(id=framework_tool_call_id(h.binding, identity),
                name=tool_descriptor.key, arguments=arguments)
            result = await governance.execute(call, governed_context, native_task=native)
            job = await jobs.get_job(result.record.job_id)
            captured.append((native, job))
            return result.record.summary

        wrapped = LangChainToolAdapter().to_governed_tools([descriptor], invoke=invoke)
        child_spec = {
            "name": "code-review-researcher",
            "description": "Run a bounded tool check",
            "system_prompt": "Call inspect_value once and report its result.",
            "model": PositionModel(responses=[
                AIMessage(id="child-tool-source", content="", tool_calls=[{
                    "name": "inspect_value", "args": {"value": "child"}, "id": "child-call"}]),
                AIMessage(id="child-tool-answer", content="child report")]),
            "tools": wrapped,
        }
        model = PositionModel(responses=[
            AIMessage(id="parent-task-source", content="", tool_calls=[{
                "name": "task", "args": {"description": "Inspect the fixed value",
                    "subagent_type": "code-review-researcher"}, "id": "delegate-call"}]),
            AIMessage(id="parent-task-answer", content="delegated result")])
        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            agent = create_deep_agent(model=model, tools=[], checkpointer=saver,
                middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[child_spec])])
            with framework_owner_scope(h.owner.runtime_owner):
                result = await agent.ainvoke({"messages": [("user", "delegate")]},
                    config_for_binding(h.binding), durability="sync")

            native, job = captured[0]
            child = child_execution_identity_from_metadata(job.metadata)
            assert child.checkpoint_namespace == native.checkpoint_namespace
            assert child.graph_task_id == native.graph_task_id
            assert child.task_path == native.task_path
            assert child.thread_id == h.binding.thread_id
            assert child.binding_fingerprint == h.binding.fingerprint
            assert job.metadata["framework_native_task"]["task_path"] == native.task_path
            assert job.status.value == "completed" and job.completed_at is not None
            assert executions == [({"value": "child"}, job.id)]
            assert result["messages"][-1].content == "delegated result"
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT checkpoint_ns,task_path FROM {h.settings.deep_agents.checkpoint_schema}.checkpoint_writes "
                    "WHERE thread_id=%s AND task_id=%s", (h.binding.thread_id, native.graph_task_id))
                writes = cur.fetchall()
            assert writes
            assert {(row["checkpoint_ns"], row["task_path"]) for row in writes} == {
                (h.binding.checkpoint_namespace + "|" + native.checkpoint_namespace,
                 native.task_path)}
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_tool_artifact_table}")
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_tool_job_table}")


@pytest.mark.asyncio
async def test_interrupted_task_stores_child_state_in_dynamic_namespace(monkeypatch):
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend
    from deepagents.middleware import SubAgentMiddleware
    from deepagents.middleware.subagents import create_sub_agent
    from langchain_core.tools import tool
    from langgraph.constants import CONFIG_KEY_CHECKPOINTER
    from langgraph.types import interrupt
    from src.application.deep_agents.native_pending import (
        collect_native_pending, collect_native_subagent_pending,
    )
    from tests.test_runtime_binding_persistence import make_binding

    @tool
    def wait_for_review(value: str) -> str:
        """Pause the child graph with its original tool input."""
        return interrupt({"review_value": value})

    child_spec = {
        "name": "code-review-researcher",
        "description": "Run a bounded child check",
        "system_prompt": "Call wait_for_review once.",
        "model": PositionModel(responses=[AIMessage(id="child-pending-source", content="", tool_calls=[{
            "name": "wait_for_review", "args": {"value": "checkpoint"}, "id": "child-pending-call"}])]),
        "tools": [wait_for_review],
    }
    model = PositionModel(responses=[
        AIMessage(id="parent-pending-source", content="", tool_calls=[{
            "name": "task", "args": {"description": "Check the fixed value",
                "subagent_type": "code-review-researcher"}, "id": "parent-pending-call"}]),
        AIMessage(id="parent-pending-answer", content="done"),
    ])
    saver = ObservedMemorySaver()
    agent = create_deep_agent(model=model, tools=[], checkpointer=saver,
        middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[child_spec])])
    config = {"configurable": {"thread_id": "nested-interrupt-native-state"}}

    await agent.ainvoke({"messages": [("user", "inspect")]}, config, durability="sync")
    snapshot = await agent.aget_state(config, subgraphs=True)

    assert snapshot.next == ("tools",)
    parent_task, = snapshot.tasks
    assert parent_task.name == "tools"
    assert parent_task.interrupts
    child_namespace = f"tools:{parent_task.id}"
    with pytest.raises(ValueError, match="Subgraph tools not found"):
        await agent.aget_state({"configurable": {"thread_id": config["configurable"]["thread_id"],
            "checkpoint_ns": child_namespace}}, subgraphs=True)
    child_graph = create_sub_agent(child_spec)
    child_config = {"configurable": {"thread_id": config["configurable"]["thread_id"],
        "checkpoint_ns": child_namespace, CONFIG_KEY_CHECKPOINTER: saver}}
    child_snapshot = await child_graph.aget_state(child_config, subgraphs=True)
    assert child_snapshot.next == ("tools",)
    assert child_snapshot.tasks and child_snapshot.tasks[0].interrupts
    assert child_snapshot.config["configurable"]["checkpoint_ns"] == child_namespace
    assert child_snapshot.values["messages"][-1].id == "child-pending-source"
    binding = make_binding("nested-interrupt-native-state", "nested-interrupt-turn")
    binding = binding.model_copy(update={"thread_id": config["configurable"]["thread_id"]})

    class BoundMemoryReader:
        runtime_source = SimpleNamespace(binding=binding, task_id="original-task")

        def __getattr__(self, name):
            return getattr(saver, name)

    reader = BoundMemoryReader()
    agent.native_subagent_schema = lambda selected: (
        create_sub_agent(child_spec) if selected == child_spec["name"] else pytest.fail(
            "pending root selected a different frozen child"))
    root_pending = await collect_native_pending(agent, reader, config)
    child_pending = await collect_native_subagent_pending(agent, reader, config, root_pending)
    assert await collect_native_subagent_pending(agent, reader, config, root_pending) == child_pending
    assert child_pending.root_checkpoint_id == root_pending.proof.checkpoint_id
    assert child_pending.root_task_id == parent_task.id
    assert child_pending.checkpoint_namespace == child_namespace
    assert child_pending.subagent_type == child_spec["name"]
    assert child_pending.checkpoint_id == child_snapshot.config["configurable"]["checkpoint_id"]
    assert child_pending.snapshot == child_snapshot and child_pending.snapshot_sha256
    assert child_pending.checkpoint_sha256 and child_pending.pending_writes_sha256
    assert child_pending.execution_authority is False
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="bound root thread"):
        await collect_native_subagent_pending(agent, reader,
            {"configurable": {"thread_id": "foreign-thread"}}, root_pending)

    from contextlib import contextmanager
    from src.application.deep_agents import native_pending as pending_module

    @contextmanager
    def original_source_graph(_cur, _settings, _source, _preparation):
        yield agent, reader

    with monkeypatch.context() as patch:
        patch.setattr("src.application.runtime.framework_native_schema.native_source_graph",
            original_source_graph)
        checked = pending_module.read_native_subagent_pending_original(
            object(), object(), reader.runtime_source, root_pending.proof, child_pending, object())
    assert checked == child_pending


@pytest.mark.asyncio
async def test_nested_model_middleware_reports_child_namespace_and_task_position():
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend
    from deepagents.middleware import SubAgentMiddleware
    from langchain.agents.middleware.types import ModelResponse
    from langchain_core.tools import tool
    from langgraph.types import interrupt
    from src.application.models.framework_model_call_policy import graph_branch_lineage
    from src.application.models.framework_model_middleware import FrameworkModelCallMiddleware

    @tool
    def wait_for_review(value: str) -> str:
        """Pause with one stable child input."""
        return interrupt({"review_value": value})

    positions = []

    async def invoke(**kwargs):
        positions.append((kwargs["branch_name"], kwargs["execution_info"].checkpoint_ns,
            kwargs["execution_info"].task_id, kwargs["purpose"]))
        return await kwargs["send"]()

    policy = SimpleNamespace(invoke=invoke, model_transport=lambda _key: None)
    owner = SimpleNamespace(binding=SimpleNamespace(binding_id="binding"), task_id="owner-task")
    child_spec = {
        "name": "code-review-researcher", "description": "Inspect the fixed value",
        "system_prompt": "Call wait_for_review once.",
        "model": PositionModel(responses=[AIMessage(id="model-child-source", content="", tool_calls=[{
            "name": "wait_for_review", "args": {"value": "nested-model"}, "id": "nested-tool-call"}])]),
        "tools": [wait_for_review],
        "middleware": [FrameworkModelCallMiddleware(policy=policy, owner=owner, model_key="test-model",
            branch_name="code-review-researcher")],
    }
    root_model = PositionModel(responses=[AIMessage(id="model-parent-source", content="", tool_calls=[{
        "name": "task", "args": {"description": "Inspect the fixed value",
            "subagent_type": "code-review-researcher"}, "id": "nested-task-call"}])])
    saver = ObservedMemorySaver()
    graph = create_deep_agent(model=root_model, tools=[], checkpointer=saver,
        middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[child_spec])])
    config = {"configurable": {"thread_id": "nested-model-position-thread"}}
    await graph.ainvoke({"messages": [("user", "inspect")]}, config, durability="sync")

    assert len(positions) == 1
    branch_name, namespace, task_id, purpose = positions[0]
    root_snapshot = await graph.aget_state(config, subgraphs=True)
    parent_task, = root_snapshot.tasks
    expected_child_namespace = f"tools:{parent_task.id}"
    child_branch, parent_branch = graph_branch_lineage(
        branch_name=branch_name, checkpoint_namespace=namespace)
    assert branch_name == "code-review-researcher" and namespace
    assert namespace == f"{expected_child_namespace}|model:{task_id}"
    assert task_id and purpose == "subagent"
    assert child_branch != "root" and parent_branch == "root"


@pytest.mark.asyncio
async def test_deepagents_task_lifecycle_callback_exposes_native_tool_position():
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend
    from deepagents.middleware import SubAgentMiddleware
    from src.application.deep_agents.runtime_adapter import DEEP_AGENT_RUN_NAME, _invoke_with_subagent_events

    observed = []

    child_spec = {
        "name": "code-review-researcher", "description": "Run a bounded child check",
        "system_prompt": "Return the fixed result.",
        "model": PositionModel(responses=[AIMessage(id="callback-child-answer", content="child answer")]),
        "tools": [],
    }
    parent_model = PositionModel(responses=[
        AIMessage(id="callback-parent-source", content="", tool_calls=[{
            "name": "task", "args": {"description": "Inspect the fixed value",
                "subagent_type": "code-review-researcher"}, "id": "callback-task-call"}]),
        AIMessage(id="callback-parent-answer", content="done"),
    ])
    saver = ObservedMemorySaver()
    agent = create_deep_agent(model=parent_model, tools=[], checkpointer=saver,
        middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[child_spec])])
    result, events = await _invoke_with_subagent_events(agent,
        {"messages": [("user", "inspect")]},
        {"configurable": {"thread_id": "callback-native-position-thread"},
            "run_name": DEEP_AGENT_RUN_NAME,
            "metadata": {"turn_id": "callback-native-position-thread"}},
        on_event=observed.append, persistence_options={"durability": "sync"})

    assert result["messages"][-1].content == "done"
    assert events == observed and [item["type"] for item in events] == ["started", "completed"]
    assert all(item["name"] == "code-review-researcher" and item["run_id"]
        and item["parent_run_id"] for item in events)
    for item in events:
        assert item["tool_call_id"] == "callback-task-call"
        assert item["checkpoint_namespace"].startswith("tools:")
        native_task_id = item["checkpoint_namespace"].removeprefix("tools:")
        matching_task_writes = [row for row in saver.observed_writes
            if row[0] == "" and row[1] == native_task_id and row[2] == item["task_path"]]
        assert matching_task_writes, (item, saver.observed_writes)


@pytest.mark.asyncio
async def test_deepagents_child_interrupt_is_a_paused_lifecycle_not_failure(monkeypatch):
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend
    from deepagents.middleware import SubAgentMiddleware
    from deepagents.middleware.subagents import create_sub_agent
    from langchain_core.tools import tool
    from langgraph.types import interrupt
    from src.application.deep_agents.native_pending import (
        collect_native_pending, collect_native_subagent_pending, validate_native_subagent_callback_position,
    )
    from src.application.deep_agents.runtime_adapter import DEEP_AGENT_RUN_NAME, _invoke_with_subagent_events
    from src.runtime.framework_message_pending_reader import (
        _is_paused_subagent_root, read_paused_subagent_pending_original,
    )
    from src.schemas.framework_approval import approval_value_hash
    from src.runtime.framework_event_completion import RuntimeCheckpointEventPrefix, RuntimeEventReference
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_runtime_binding_persistence import make_binding

    @tool
    def pause_for_review(value: str) -> str:
        """Pause the child graph with an original interrupt value."""
        return interrupt({"review_value": value})

    child_spec = {
        "name": "code-review-researcher", "description": "Run a bounded child check",
        "system_prompt": "Pause for review.",
        "model": PositionModel(responses=[AIMessage(id="paused-child-source", content="", tool_calls=[{
            "name": "pause_for_review", "args": {"value": "fixed"}, "id": "paused-child-call"}])]),
        "tools": [pause_for_review],
    }
    parent_model = PositionModel(responses=[AIMessage(id="paused-parent-source", content="", tool_calls=[{
        "name": "task", "args": {"description": "Inspect the fixed value",
            "subagent_type": "code-review-researcher"}, "id": "paused-task-call"}])])
    saver = ObservedMemorySaver()
    agent = create_deep_agent(model=parent_model, tools=[], checkpointer=saver,
        middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[child_spec])])
    config = {"configurable": {"thread_id": "callback-paused-child-thread"}}
    _, events = await _invoke_with_subagent_events(agent,
        {"messages": [("user", "inspect")]},
        {**config, "run_name": DEEP_AGENT_RUN_NAME,
            "metadata": {"turn_id": "callback-paused-child-thread"}},
        on_event=None, persistence_options={"durability": "sync"})
    snapshot = await agent.aget_state(config)

    assert snapshot.next == ("tools",) and len(snapshot.tasks) == 1
    assert snapshot.tasks[0].interrupts
    assert [item["type"] for item in events] == ["started", "paused"], events
    assert events[0]["run_id"] == events[1]["run_id"]
    binding = make_binding("callback-paused-child-thread", config["configurable"]["thread_id"])

    class BoundMemoryReader:
        runtime_source = SimpleNamespace(binding=binding, task_id="original-task")

        def __getattr__(self, name):
            return getattr(saver, name)

    reader = BoundMemoryReader()
    agent.native_subagent_schema = lambda selected: (
        create_sub_agent(child_spec) if selected == child_spec["name"] else pytest.fail(
            "pending root selected a different frozen child"))
    root_pending = await collect_native_pending(agent, reader, config)
    assert _is_paused_subagent_root(root_pending)
    child_pending = await collect_native_subagent_pending(agent, reader, config, root_pending)
    checked_events = validate_native_subagent_callback_position(binding, root_pending, child_pending, events)
    assert checked_events == tuple(events)

    source = RuntimeCheckpointSource(binding=binding, owner_epoch=1, task_id="original-task",
        attempt_id="original-attempt", worker_id="original-worker")
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    initial_event = {"id": "initial", "timestamp": "2026-12-09T00:00:00+00:00",
        "type": "runtime.turn_started", "payload": {"turn_id": binding.turn_id, "step": 1}}
    callback_log = [
        {"id": f"callback-{index}", "timestamp": f"2026-12-09T00:00:0{index}+00:00",
            "type": "graph.subagent_" + item["type"],
            "payload": {"turn_id": binding.turn_id, "step": index + 2, "subagent_event": item}}
        for index, item in enumerate(events)
    ]
    references = [RuntimeEventReference(event_id=item["id"], timestamp=item["timestamp"],
        event_sequence=index + 1, intent_sha256=approval_value_hash(item),
        row_sha256=f"{index + 1:064x}") for index, item in enumerate([initial_event, *callback_log])]
    prefix_values = {
        "schema_version": 1,
        "scope": "checkpoint_graph_event_prefix_only",
        "binding_fingerprint": binding.fingerprint,
        "graph_input_sha256": "a" * 64,
        "task_id": source.task_id,
        "attempt_id": source.attempt_id,
        "owner_epoch": source.owner_epoch,
        "worker_id": source.worker_id,
        "checkpoint_id": root_pending.proof.checkpoint_id,
        "checkpoint_sha256": root_pending.proof.checkpoint_sha256,
        "checkpoint_timestamp": root_pending.checkpoint_timestamp,
        "returned_event_offset": 1,
        "events": [item.model_dump(mode="json") for item in references],
    }
    prefix_values["prefix_sha256"] = approval_value_hash(prefix_values)
    prefix = RuntimeCheckpointEventPrefix.model_validate(prefix_values)
    from dataclasses import replace

    root_pending = replace(root_pending, checkpoint_event_prefix=prefix.model_dump(mode="json"))
    from src.application.deep_agents import native_pending as native_pending_module
    from src.runtime import framework_message_pending_reader as pending_reader_module

    # This remains a reader-composition test. Durable SQL tail validation has
    # its own live test, rather than inventing a cursor around InMemorySaver.
    monkeypatch.setattr(pending_reader_module, "read_paused_subagent_event_tail",
        lambda *_args, **_kwargs: ([], ()))
    preparation = SimpleNamespace(runtime_preparation=object())
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(native_pending_module, "read_native_subagent_pending_original",
            lambda _cur, _settings, _source, _proof, expected, _preparation: expected)
        patch.setattr(pending_reader_module, "read_checkpoint_event_prefix",
            lambda _cur, _settings, _source, _preparation, _native: [initial_event, *callback_log])
        patch.setattr("src.application.runtime.turn_projection.project_deep_agent_checkpoint_callback_facts",
            lambda _preparation, *, event_log, returned_event_offset:
                SimpleNamespace(subagent_events=tuple(item["payload"]["subagent_event"]
                    for item in event_log[returned_event_offset:])))
        paused_read = read_paused_subagent_pending_original(
            object(), SimpleNamespace(_settings=object()), source, root_pending, child_pending, preparation)
    assert paused_read.subagent_events == tuple(events)
    assert paused_read.event_references == tuple(references)
    assert paused_read.execution_authority is False and paused_read.original_sha256
    paused_link = SimpleNamespace(pending_sha256_version=8,
        pending_sha256=paused_read.original_sha256, pending_source=source,
        native_pending_proof=root_pending.proof.model_dump(mode="json"),
        native_event_references=[item.model_dump(mode="json") for item in references])
    assert pending_reader_module.pending_recovery_sha256_matches(
        paused_read, paused_link, stage_schema_version=61)
    for field in ("event_log", "subagent_events"):
        changed_read = deepcopy(paused_read)
        getattr(changed_read, field)[-1]["type"] = "foreign"
        assert not pending_reader_module.pending_recovery_sha256_matches(
            changed_read, paused_link, stage_schema_version=61), field

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(pending_reader_module, "_pending_originals", lambda *_args, **_kwargs: (preparation, source))
        patch.setattr(pending_reader_module, "_collect_pending_native",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=root_pending))
        patch.setattr(pending_reader_module, "_collect_pending_paused_subagent",
            lambda *_args, **_kwargs: asyncio.sleep(0, result=child_pending))
        patch.setattr(pending_reader_module, "_read_paused_subagent_originals",
            lambda *_args, **_kwargs: paused_read)
        routed_read = await pending_reader_module.read_pending_message(
            SimpleNamespace(_settings=object()), binding, source.task_id, native_reader=object())
    assert routed_read is paused_read

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(native_pending_module, "read_native_subagent_pending_original",
            lambda _cur, _settings, _source, _proof, expected, _preparation: expected)
        patch.setattr(pending_reader_module, "read_checkpoint_event_prefix",
            lambda _cur, _settings, _source, _preparation, _native: [initial_event, *callback_log])
        patch.setattr("src.application.runtime.turn_projection.project_deep_agent_checkpoint_callback_facts",
            lambda _preparation, *, event_log, returned_event_offset: SimpleNamespace(subagent_events=()))
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="lifecycle is incomplete"):
            read_paused_subagent_pending_original(
                object(), SimpleNamespace(_settings=object()), source, root_pending, child_pending, preparation)

    child_reads = iter((child_pending, replace(child_pending, checkpoint_sha256="b" * 64)))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(native_pending_module, "read_native_subagent_pending_original",
            lambda *_args: next(child_reads))
        patch.setattr(pending_reader_module, "read_checkpoint_event_prefix",
            lambda _cur, _settings, _source, _preparation, _native: [initial_event, *callback_log])
        patch.setattr("src.application.runtime.turn_projection.project_deep_agent_checkpoint_callback_facts",
            lambda _preparation, *, event_log, returned_event_offset:
                SimpleNamespace(subagent_events=tuple(item["payload"]["subagent_event"]
                    for item in event_log[returned_event_offset:])))
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="changed while verifying"):
            read_paused_subagent_pending_original(
                object(), SimpleNamespace(_settings=object()), source, root_pending, child_pending, preparation)

    for index, field in ((0, "tool_call_id"), (0, "checkpoint_namespace"),
        (0, "task_path"), (0, "name"), (0, "parent_run_id"), (1, "run_id"), (1, "type")):
        changed = deepcopy(events)
        changed[index][field] = "foreign" if field != "type" else "failed"
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="native task position"):
            validate_native_subagent_callback_position(binding, root_pending, child_pending, changed)
    changed = deepcopy(events)
    changed[0]["untrusted"] = "extra"
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="native task position"):
        validate_native_subagent_callback_position(binding, root_pending, child_pending, changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_model", "after_model"])
async def test_child_safe_pause_rebuilds_graph_and_resumes_only_the_exact_interrupt(boundary):
    from contextlib import nullcontext
    from tests.test_runtime_binding_persistence import make_binding

    binding = make_binding("safe-child-session", "safe-child-turn")
    saver = ObservedMemorySaver()
    saver.runtime_source = SimpleNamespace(binding=binding, task_id="source")
    await _exercise_child_safe_pause(binding, boundary, lambda **_: nullcontext(saver))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_model", "after_model"])
async def test_child_safe_pause_reopens_fenced_postgres_before_resume(checkpoint_harness, boundary):
    from contextlib import asynccontextmanager
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_framework_checkpoint_fencing import start

    h = checkpoint_harness
    await start(h)
    await h.tasks.renew_framework_execution(h.owner, 120)
    owner = h.owner.runtime_owner
    source = RuntimeCheckpointSource.model_validate(owner.model_dump(exclude={"owner_token"}))

    @asynccontextmanager
    async def open_saver(*, source_only=False):
        provider = DeepAgentCheckpointProvider(h.settings)
        try:
            async with provider.open(**({"source": source} if source_only else {"owner": owner})) as saver:
                yield saver
        finally:
            await provider.close()

    with framework_owner_scope(owner):
        await _exercise_child_safe_pause(h.binding, boundary, open_saver)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_model", "after_model"])
async def test_adapter_captures_and_rechecks_the_dynamic_child_before_resume(tmp_path, boundary):
    from contextlib import nullcontext
    from tests.test_runtime_binding_persistence import make_binding
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    binding = make_binding("audit-session", "audit-turn")
    saver = ObservedMemorySaver()
    saver.runtime_source = RuntimeCheckpointSource(binding=binding, task_id="source", owner_epoch=1,
        attempt_id="attempt", worker_id="worker")
    saver.runtime_owner = SimpleNamespace(binding=binding)
    await _exercise_adapter_pause(tmp_path, boundary, binding, lambda: nullcontext(saver))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_model", "after_model"])
async def test_adapter_reopens_postgres_and_rechecks_the_dynamic_child(checkpoint_harness, tmp_path, boundary):
    from contextlib import asynccontextmanager
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from tests.test_framework_checkpoint_fencing import start

    h = checkpoint_harness
    await start(h)
    await h.tasks.renew_framework_execution(h.owner, 120)
    owner = h.owner.runtime_owner

    @asynccontextmanager
    async def open_saver():
        provider = DeepAgentCheckpointProvider(h.settings)
        try:
            async with provider.open(owner=owner) as saver:
                yield saver
        finally:
            await provider.close()

    def verify_transaction(original, pause, messages):
        from src.application.deep_agents.native_pause import require_native_pause_original
        from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
        from src.schemas.runtime_binding import RuntimeCheckpointSource

        source = RuntimeCheckpointSource.model_validate(owner.model_dump(exclude={"owner_token"}))
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            assert require_native_pause_original(cur, h.settings, source, original, pause, messages) == []
            changed = pause.model_copy(update={"subagent": pause.subagent.model_copy(
                update={"checkpoint_id": "foreign-child-head"})})
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="subagent pause"):
                require_native_pause_original(cur, h.settings, source, original, changed, messages)

    with framework_owner_scope(owner):
        await _exercise_adapter_pause(tmp_path, boundary, h.binding, open_saver, verify_transaction)


async def _exercise_adapter_pause(tmp_path, boundary, binding, open_saver, verify_transaction=None):
    from dataclasses import replace
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeError
    from src.schemas.framework_graph_input import FrameworkNativePause, parse_graph_input_asset
    from tests.test_deep_agent_runtime_adapter import subagent_audit_fixture
    from tests.test_framework_harness_settings import original_asset, with_child_pause
    from tests.test_framework_pause_adapter import PauseProbe

    events = []
    probe = PauseProbe()

    async def on_event(event):
        events.append(event)
        if len(events) == 1 and boundary == "before_model":
            probe.requested = True

    async def on_model(number):
        if number == 2 and boundary == "after_model":
            probe.requested = True

    adapter, request, calls = subagent_audit_fixture(tmp_path, on_event, before_model=on_model)
    raw = original_asset(cognitive=True, binding=binding)
    raw["context"].pop("skill_keys")
    raw["context"].update(request.context)
    raw.update(messages=request.messages, system_prompt=request.system_prompt)
    original = parse_graph_input_asset(with_child_pause(raw))
    request = replace(request, session_id=binding.session_id, turn_id=binding.turn_id,
        checkpoint_namespace=binding.checkpoint_namespace, trace_id=original.trace_id, model_key=original.model_key,
        context=original.context, pause_probe=probe, subagent_pause_input=original,
        **original.harness_settings.adapter_options())

    async def execute(**changes):
        fresh = DeepAgentRuntimeAdapter(model_resolver=adapter._model_resolver, checkpointer_factory=open_saver)
        return await fresh.execute(replace(request, **changes))

    result = await execute()
    assert [event["type"] for event in events] == ["started", "paused"]
    assert len(calls) == (1 if boundary == "before_model" else 2)
    pause = FrameworkNativePause.model_validate(result.metadata["native_pause"])
    assert pause.schema_version == 3 and pause.boundary == boundary
    assert pause.task_name == "tools" and pause.subagent.checkpoint_namespace == "tools:" + pause.task_id
    assert pause.subagent.task_name == "framework_pause." + boundary
    assert pause.subagent.checkpoint_id and pause.subagent.checkpoint_id != pause.checkpoint_id
    assert not result.interrupts and not result.native_interrupts and not result.output_text
    if verify_transaction is not None:
        await asyncio.to_thread(verify_transaction, original, pause, result.framework_messages)
    resume = {pause.interrupt_id: pause.resume_value}
    probe.requested = False
    for field in ("checkpoint_id", "task_id"):
        changed = pause.model_dump(mode="json")
        changed["subagent"][field] = "foreign"
        with pytest.raises(DeepAgentRuntimeError, match="subagent pause"):
            await execute(resume=resume, resume_subagent_pause=FrameworkNativePause.model_validate(changed))
    with pytest.raises(DeepAgentRuntimeError, match="subagent pause"):
        await execute(resume=resume)
    with pytest.raises(DeepAgentRuntimeError, match="subagent pause"):
        await execute(resume=resume, subagent_pause_input=None)
    assert len(events) == 2 and len(calls) == (1 if boundary == "before_model" else 2)
    resumed = await execute(resume=resume, resume_subagent_pause=pause)
    assert resumed.output_text == "parent answer" and len(calls) == 3
    assert [event["type"] for event in events] == ["started", "paused", "started", "completed"]
    assert {item["checkpoint_namespace"] for item in events} == {pause.subagent.checkpoint_namespace}
    assert [item["content"] for item in resumed.messages if item["role"] == "tool"] == ["child evidence"]


async def _exercise_child_safe_pause(binding, boundary, open_saver):
    from dataclasses import replace
    from deepagents.middleware import SubAgentMiddleware
    from deepagents.middleware.subagents import create_sub_agent
    from langgraph.types import Command, Interrupt
    from src.application.deep_agents.native_pause import FrameworkPauseMiddleware, FRAMEWORK_PAUSE_RESUME_TYPE
    from src.application.deep_agents.native_pending import (
        collect_native_pending, collect_native_subagent_pending, validate_native_subagent_callback_position,
    )
    from src.application.deep_agents.runtime_adapter import DEEP_AGENT_RUN_NAME, _invoke_with_subagent_events
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from tests.test_framework_pause_adapter import CountedModel, PauseProbe
    probe = PauseProbe(requested=boundary == "before_model")
    config = {"configurable": {"thread_id": binding.thread_id}, "run_name": DEEP_AGENT_RUN_NAME,
        "metadata": {"turn_id": binding.turn_id}}

    def build(parent, child, saver):
        spec = {"name": "code-review-researcher", "description": "Inspect one value",
            "system_prompt": "Inspect the fixed value.", "model": child, "tools": [],
            "middleware": [FrameworkPauseMiddleware(turn_id=binding.turn_id, pause_probe=probe)]}
        graph = create_deep_agent(model=parent, tools=[], checkpointer=saver,
            middleware=[SubAgentMiddleware(backend=StateBackend(), subagents=[spec])])
        graph.native_subagent_schema = lambda name: create_sub_agent(spec)
        return graph

    parent = CountedModel(responses=[AIMessage(id="delegate", content="", tool_calls=[{
        "name": "task", "id": "delegate-call", "args": {"description": "Inspect",
            "subagent_type": "code-review-researcher"}}])])
    child = CountedModel(responses=[AIMessage(id="child-answer", content="child result")],
        after_invoke=lambda: setattr(probe, "requested", True))
    async with open_saver() as writer:
        graph = build(parent, child, writer)
        values, events = await _invoke_with_subagent_events(graph, {"messages": [("user", "inspect")]},
            config, on_event=None, persistence_options={"durability": "sync"})
    async with open_saver(source_only=True) as reader:
        graph = build(parent, child, reader)
        root = await collect_native_pending(graph, reader, config)
        pending = await collect_native_subagent_pending(graph, reader, config, root)
    assert validate_native_subagent_callback_position(binding, root, pending, events) == tuple(events)
    signal, = values["__interrupt__"]
    task, = pending.snapshot.tasks
    assert signal.value["boundary"] == boundary
    assert parent.calls == 1 and child.calls == int(boundary == "after_model")
    foreign = Interrupt(id=signal.id, value={**signal.value, "turn_id": "other-turn"})
    for interrupts in ((foreign,), (signal, signal)):
        changed = replace(pending, snapshot=pending.snapshot._replace(
            tasks=(task._replace(interrupts=interrupts),)))
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="native interrupt"):
            validate_native_subagent_callback_position(binding, root, changed, events)

    probe.requested = False
    fresh_parent = CountedModel(responses=[AIMessage(id="complete", content="done")])
    fresh_child = CountedModel(responses=[AIMessage(id="child-answer", content="child result")])
    async with open_saver() as writer:
        resumed = build(fresh_parent, fresh_child, writer)
        result, resumed_events = await _invoke_with_subagent_events(resumed,
            Command(resume={signal.id: {"type": FRAMEWORK_PAUSE_RESUME_TYPE, "turn_id": binding.turn_id}}),
            config, on_event=None, persistence_options={"durability": "sync"})
        assert not (await resumed.aget_state(config)).next
    assert [item["type"] for item in resumed_events] == ["started", "completed"]
    assert resumed_events[0]["checkpoint_namespace"] == pending.checkpoint_namespace
    assert not result.get("__interrupt__") and result["messages"][-1].content == "done"
    assert [item.content for item in result["messages"] if isinstance(item, ToolMessage)] == ["child result"]
    assert fresh_parent.calls == 1 and child.calls + fresh_child.calls == 1


@pytest.mark.asyncio
async def test_source_reader_rechecks_interrupted_task_child_with_postgres(checkpoint_harness, tmp_path):
    from deepagents import create_deep_agent
    from deepagents.backends import StateBackend
    from deepagents.middleware import SubAgentMiddleware
    from langchain_core.tools import tool
    from langgraph.types import interrupt
    from src.application.models.framework_model_middleware import FrameworkModelCallMiddleware
    from src.application.deep_agents.native_pending import (
        collect_native_pending, collect_native_subagent_pending, read_native_subagent_pending_original,
    )
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.application.models.framework_model_call_policy import graph_model_checkpoint_namespace
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.schemas.framework_harness_settings import FrameworkHarnessSettings, HARNESS_SETTINGS_KEY
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_framework_approval_graph_input import rehash
    from tests.test_framework_checkpoint_fencing import start
    from tests.test_framework_graph_input_asset import prepared_graph_input

    h = checkpoint_harness
    @tool
    def wait_for_review(value: str) -> str:
        """Pause the child graph with its original tool input."""
        return interrupt({"review_value": value})

    parent_model = PositionModel(responses=[AIMessage(id="pg-parent-source", content="", tool_calls=[{
        "name": "task", "args": {"description": "Inspect the fixed value",
            "subagent_type": "code-review-researcher"}, "id": "pg-parent-call"}])])
    child_model = PositionModel(responses=[AIMessage(id="pg-child-source", content="", tool_calls=[{
        "name": "wait_for_review", "args": {"value": "pg-child"}, "id": "pg-child-call"}])])
    model_positions = []

    async def governed_model_invoke(**kwargs):
        info = kwargs["execution_info"]
        model_positions.append((kwargs["branch_name"], info.checkpoint_ns, info.task_id, kwargs["purpose"]))
        return await kwargs["send"]()

    model_policy = SimpleNamespace(invoke=governed_model_invoke, model_transport=lambda _key: None)
    context = {"project_root": str(tmp_path)}
    settings = FrameworkHarnessSettings(pilot_stage="DA-E4", read_only_filesystem_enabled=True,
        read_only_max_file_size_mb=10, read_only_max_output_chars=120000, cognitive_planning_enabled=False,
        cognitive_subagents_enabled=True, max_subagent_calls_per_turn=1,
        subagent_model_call_limit=6, subagent_tool_call_limit=12)
    raw = prepared_graph_input(h.binding, h.owner.trace_id).model_dump(mode="json")
    raw["context"].update(context)
    raw["context"][HARNESS_SETTINGS_KEY] = settings.model_dump(mode="json")
    raw["runtime_preparation"]["initial_state"]["context_bundle"].update(context)
    raw["runtime_preparation"]["initial_state"]["context_bundle"][HARNESS_SETTINGS_KEY] = settings.model_dump(mode="json")
    raw["feature_flags"].update(harness_settings_version=1, read_only_filesystem=True,
        cognitive_planning=False, cognitive_subagents=True, governed_tools=True)
    preparation = parse_graph_input_asset(rehash(raw))
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    adapter = DeepAgentRuntimeAdapter(model_resolver=None)
    options, cleanup = adapter._configure_harness(parent_model, read_only_filesystem_enabled=True,
        read_only_max_file_size_mb=10, context=context, cognitive_subagents_enabled=True)
    options["subagents"] = [{
        "name": "code-review-researcher", "description": "Inspect the fixed value",
        "system_prompt": "Call wait_for_review once.", "model": child_model, "tools": [wait_for_review],
        "middleware": [FrameworkModelCallMiddleware(policy=model_policy, owner=h.owner.runtime_owner,
            model_key="test-model", branch_name="code-review-researcher")],
    }]

    await start(h)
    try:
        async with h.provider.open(owner=h.owner.runtime_owner) as writer:
            agent = create_deep_agent(model=parent_model, tools=[], checkpointer=writer,
                middleware=[SubAgentMiddleware(backend=options["backend"], subagents=options["subagents"])])
            with framework_owner_scope(h.owner.runtime_owner):
                await agent.ainvoke({"messages": [("user", "delegate")]},
                    {"configurable": {"thread_id": h.binding.thread_id}}, durability="sync")
            branch_name, model_namespace, model_task_id, model_purpose = model_positions[0]
            root_task_id = (await agent.aget_state(
                {"configurable": {"thread_id": h.binding.thread_id}})).tasks[0].id
            assert model_namespace == f"tools:{root_task_id}|model:{model_task_id}"
            assert branch_name == "code-review-researcher" and model_purpose == "subagent"
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT checkpoint_ns,task_path FROM {h.settings.deep_agents.checkpoint_schema}.checkpoint_writes "
                    "WHERE thread_id=%s AND task_id=%s", (h.binding.thread_id, model_task_id))
                model_writes = cur.fetchall()
            assert model_writes
            model_node_namespace = graph_model_checkpoint_namespace(
                checkpoint_namespace=model_namespace, task_id=model_task_id)
            assert model_namespace.endswith(f"|model:{model_task_id}")
            assert {row["checkpoint_ns"] for row in model_writes} == {
                h.binding.checkpoint_namespace + "|" + model_node_namespace}
        async with h.provider.open(source=source) as reader:
            graph = adapter.native_schema(preparation, source=source, saver=reader)
            root_config = {"configurable": {"thread_id": h.binding.thread_id}}
            root_pending = await collect_native_pending(graph, reader, root_config)
            child_pending = await collect_native_subagent_pending(graph, reader, root_config, root_pending)
            assert child_pending.subagent_type == "code-review-researcher"
            assert child_pending.snapshot.values["messages"][-1].id == "pg-child-source"
            assert child_pending.execution_authority is False
        from src.application.runtime.framework_native_schema import native_schema_read_scope, native_source_graph
        from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, h.settings)
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="original graph execution checkpoint"):
                with native_schema_read_scope(cur):
                    with native_source_graph(cur, h.settings, source, preparation) as (first_graph, first_reader):
                        pass
                    assert read_native_subagent_pending_original(
                        cur, h.settings, source, root_pending.proof, child_pending, preparation) == child_pending
                    with native_source_graph(cur, h.settings, source, preparation) as (same_graph, same_reader):
                        assert same_graph is first_graph and same_reader is first_reader
                    other = source.model_copy(update={"worker_id": "different-reader"})
                    with native_source_graph(cur, h.settings, other, preparation) as (other_graph, other_reader):
                        assert other_graph is not first_graph and other_reader.runtime_source == other
                    cur.execute(f"UPDATE {h.settings.deep_agents.checkpoint_schema}.checkpoints "
                        "SET metadata=metadata - 'source' WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s",
                        (h.binding.thread_id, h.binding.checkpoint_namespace, root_pending.proof.checkpoint_id))
                    assert cur.rowcount == 1
                    read_native_subagent_pending_original(
                        cur, h.settings, source, root_pending.proof, child_pending, preparation)
            connection.rollback()
            configure_runtime_owner_transaction(cur, h.settings)
            with native_source_graph(cur, h.settings, source, preparation) as (fresh_graph, fresh_reader):
                assert fresh_graph is not first_graph and fresh_reader is not first_reader
            checked = read_native_subagent_pending_original(
                cur, h.settings, source, root_pending.proof, child_pending, preparation)
        assert checked == child_pending
    finally:
        if cleanup is not None:
            cleanup()


@pytest.mark.asyncio
async def test_subagent_model_ledger_position_maps_to_postgres_child_writes(harness, tmp_path, monkeypatch):
    import json
    from deepagents import create_deep_agent
    from deepagents.middleware import SubAgentMiddleware
    from deepagents.middleware.subagents import create_sub_agent
    from langchain_core.messages import AIMessage, messages_from_dict
    from langchain_core.tools import tool
    from langgraph.constants import CONFIG_KEY_CHECKPOINTER
    from langgraph.types import interrupt
    from src.application.models.framework_model_call_policy import graph_model_checkpoint_namespace
    from src.application.deep_agents.model_call_middleware import FrameworkModelCallMiddleware
    from src.runtime.framework_message_pending_reader import require_settled_pending_subagent_model_call
    from src.runtime.execution_context import framework_owner_scope
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.schemas.framework_harness_settings import FrameworkHarnessSettings, HARNESS_SETTINGS_KEY
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_framework_chat_models import _config, _provider, _tool_reply
    from tests.test_framework_model_policy import governed
    from tests.test_framework_approval_graph_input import rehash
    from tests.test_framework_graph_input_asset import prepared_graph_input
    from tests.test_framework_model_result_import import wire_evidence

    @tool
    def wait_for_review(value: str) -> str:
        """Pause the child graph with its original tool input."""
        return interrupt({"review_value": value})

    task_reply = _tool_reply("openai_chat_completions")
    task_reply["choices"][0]["message"]["tool_calls"][0]["function"] = {
        "name": "task", "arguments": json.dumps({"description": "Inspect the fixed value",
            "subagent_type": "code-review-researcher"})}
    child_reply = _tool_reply("openai_chat_completions")
    child_reply["choices"][0]["message"]["tool_calls"][0]["function"] = {
        "name": "wait_for_review", "arguments": json.dumps({"value": "ledger-child"})}

    def response_for(request_body):
        names = {item["function"]["name"] for item in request_body.get("tools", [])}
        if "task" in names:
            return task_reply
        if "wait_for_review" in names:
            return child_reply
        pytest.fail(f"Unexpected model tool surface: {sorted(names)}")

    with _provider("openai_chat_completions", response_factory=response_for) as (url, requests):
        config = _config("openai_chat_completions", url)
        async with governed(harness, config) as h:
            wire_evidence(h, monkeypatch)
            model = await h.models.resolve_langchain_chat_model(config.key)
            context = {"project_root": str(tmp_path)}
            harness_settings = FrameworkHarnessSettings(pilot_stage="DA-E4",
                read_only_filesystem_enabled=True, read_only_max_file_size_mb=10,
                read_only_max_output_chars=120000, cognitive_planning_enabled=False,
                cognitive_subagents_enabled=True, max_subagent_calls_per_turn=1,
                subagent_model_call_limit=6, subagent_tool_call_limit=12)
            raw = prepared_graph_input(h.binding, h.owner.trace_id).model_dump(mode="json")
            raw["context"].update(context)
            raw["context"][HARNESS_SETTINGS_KEY] = harness_settings.model_dump(mode="json")
            raw["runtime_preparation"]["initial_state"]["context_bundle"].update(context)
            raw["runtime_preparation"]["initial_state"]["context_bundle"][HARNESS_SETTINGS_KEY] = (
                harness_settings.model_dump(mode="json"))
            raw["feature_flags"].update(harness_settings_version=1, read_only_filesystem=True,
                cognitive_planning=False, cognitive_subagents=True, governed_tools=True)
            preparation = parse_graph_input_asset(rehash(raw))
            source = RuntimeCheckpointSource.model_validate(
                h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
            options, cleanup = h.adapter._configure_harness(model, read_only_filesystem_enabled=True,
                read_only_max_file_size_mb=10, context=context, cognitive_subagents_enabled=True)
            options["subagents"] = [{
                "name": "code-review-researcher", "description": "Inspect the fixed value",
                "system_prompt": "Call wait_for_review once.", "model": model, "tools": [wait_for_review],
                "middleware": [FrameworkModelCallMiddleware(policy=h.policy, owner=h.owner.runtime_owner,
                    model_key=config.key, branch_name="code-review-researcher")],
            }]
            try:
                async with h.provider.open(owner=h.owner.runtime_owner) as saver:
                    agent = create_deep_agent(model=model, tools=[], checkpointer=saver,
                        middleware=[
                            FrameworkModelCallMiddleware(policy=h.policy, owner=h.owner.runtime_owner,
                                model_key=config.key),
                            SubAgentMiddleware(backend=options["backend"], subagents=options["subagents"]),
                        ])
                    with framework_owner_scope(h.owner.runtime_owner):
                        await agent.ainvoke({"messages": [("user", "delegate")]},
                            {"configurable": {"thread_id": h.binding.thread_id}}, durability="sync")
                    root_snapshot = await agent.aget_state(
                        {"configurable": {"thread_id": h.binding.thread_id}}, subgraphs=True)
                    root_task, = root_snapshot.tasks
                    child_namespace = f"tools:{root_task.id}"
                    child_graph = create_sub_agent(options["subagents"][0])
                    child_snapshot = await child_graph.aget_state({"configurable": {
                        "thread_id": h.binding.thread_id, "checkpoint_ns": child_namespace,
                        CONFIG_KEY_CHECKPOINTER: saver}}, subgraphs=True)
                    snapshot = await h.calls.snapshot(h.binding)
                    child_call, = [item for item in snapshot.calls if item.intent.purpose == "subagent"]
                    assert child_call.phase == "completed" and child_call.settled_response_id
                    assert child_call.intent.checkpoint_namespace is not None
                    model_task_id = child_call.intent.checkpoint_namespace.rsplit("|model:", 1)[-1]
                    assert child_call.intent.checkpoint_namespace == f"{child_namespace}|model:{model_task_id}"
                    model_node_namespace = graph_model_checkpoint_namespace(
                        checkpoint_namespace=child_call.intent.checkpoint_namespace,
                        task_id=model_task_id)
                    assert model_node_namespace == child_namespace
                    selected_child_call = require_settled_pending_subagent_model_call(
                        h.binding,
                        SimpleNamespace(task_id=h.owner.runtime_owner.task_id,
                            attempt_id=h.owner.runtime_owner.attempt_id,
                            owner_epoch=h.owner.runtime_owner.owner_epoch),
                        SimpleNamespace(execution_authority=False, checkpoint_namespace=child_namespace),
                        snapshot, model_task_id=model_task_id, branch_name="code-review-researcher",
                        checkpoint_namespace=child_call.intent.checkpoint_namespace)
                    assert selected_child_call == child_call
                    settled_response, = [item for item in child_call.response_observations
                        if item.observation_id == child_call.settled_response_id]
                    response_payload = await h.evidence.read_response(
                        h.binding, child_call.intent, settled_response.response)
                    assert response_payload["kind"] == "langchain_messages"
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT checkpoint_ns,checkpoint_id,type,blob FROM "
                            f"{h.settings.deep_agents.checkpoint_schema}.checkpoint_writes "
                            "WHERE thread_id=%s AND task_id=%s AND channel='messages'",
                            (h.binding.thread_id, model_task_id))
                        writes = cur.fetchall()
                    assert writes and {row["checkpoint_ns"] for row in writes} == {
                        h.binding.checkpoint_namespace + "|" + child_namespace}
                    write_messages = []
                    for row in writes:
                        checkpoint = await saver.aget_tuple({"configurable": {
                            "thread_id": h.binding.thread_id,
                            "checkpoint_ns": model_node_namespace,
                            "checkpoint_id": row["checkpoint_id"]}})
                        assert checkpoint is not None
                        value = saver.serde.loads_typed((row["type"], bytes(row["blob"])))
                        write_messages.extend(value if isinstance(value, list) else [value])
                    native_messages = [message for message in write_messages if isinstance(message, AIMessage)]
                    assert len(native_messages) == 1
                    assert native_messages == messages_from_dict(response_payload["data"]["messages"])
                    assert len(requests) == 2
                    assert len(snapshot.calls) == 2 and all(item.phase == "completed" for item in snapshot.calls)
                from src.application.deep_agents.native_pending import (
                    collect_native_pending, collect_native_subagent_pending,
                )
                from src.runtime.framework_message_pending_reader import read_settled_pending_subagent_original

                async with h.provider.open(source=source) as reader:
                    graph = h.adapter.native_schema(preparation, source=source, saver=reader)
                    root_config = {"configurable": {"thread_id": h.binding.thread_id}}
                    root_pending = await collect_native_pending(graph, reader, root_config)
                    child_pending = await collect_native_subagent_pending(
                        graph, reader, root_config, root_pending)
                original = await read_settled_pending_subagent_original(
                    h.tasks, h.binding, source, root_pending.proof, child_pending, preparation,
                    model_task_id=model_task_id, branch_name="code-review-researcher",
                    checkpoint_namespace=child_call.intent.checkpoint_namespace, evidence=h.evidence)
                assert original.model_call == child_call and original.execution_authority is False
            finally:
                if cleanup is not None:
                    cleanup()


def config_for_binding(binding):
    return {"configurable": {"thread_id": binding.thread_id}}
