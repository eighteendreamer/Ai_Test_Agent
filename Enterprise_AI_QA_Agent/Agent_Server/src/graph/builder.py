from __future__ import annotations

import inspect

from langgraph.graph import END, START, StateGraph

from src.application.context.mcp_runtime_service import MCPRuntimeService
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.application.context.turn_context_assembly import TurnContextAssembly
from src.application.test_cases.embedding_service import TestCaseEmbeddingService
from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.observability import LangSmithObservabilityAdapter, TraceContext
from src.application.permissions.permission_service import PermissionService
from src.application.projects.project_service import ProjectService
from src.application.prompting.prompt_assembly_service import PromptAssemblyService
from src.application.skills.skill_runtime_service import SkillRuntimeService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.core.safety_gate import SafetyGate
from src.graph.nodes.context_builder import build_context_builder_node
from src.graph.nodes.finalizer import build_finalizer_node
from src.graph.nodes.model_invoker import build_model_invoker_node, route_after_model_invoker
from src.graph.nodes.permission_gate import build_permission_gate
from src.graph.nodes.planner import planner
from src.graph.nodes.prompt_assembler import build_prompt_assembler_node
from src.graph.nodes.responder import responder
from src.graph.nodes.router import build_router_node
from src.graph.nodes.tool_executor import build_tool_executor_node
from src.graph.state import AgentGraphState
from src.registry.agents import AgentRegistry
from src.registry.models import ModelRegistry
from src.registry.skills import SkillRegistry
from src.registry.tools import ToolRegistry
from src.runtime.control import RuntimeControlRegistry


def route_graph_entry(state: AgentGraphState) -> str:
    """Resume a paused graph from its persisted next-node cursor."""
    cursor = state.get("resume_at")
    if not cursor:
        return "context_builder"
    if cursor in {"context_builder", "model_invoker"}:
        return cursor
    raise ValueError(f"unsupported paused graph cursor: {cursor}")


def build_turn_context_assembly(
    *,
    agent_registry: AgentRegistry,
    tool_registry: ToolRegistry,
    model_registry: ModelRegistry,
    skill_registry: SkillRegistry,
    skill_runtime_service: SkillRuntimeService,
    mcp_runtime_service: MCPRuntimeService,
    memory_runtime_service: MemoryRuntimeService | None,
    test_case_embedding_service: TestCaseEmbeddingService | None,
    permission_service: PermissionService,
    prompt_assembly_service: PromptAssemblyService,
    project_service: ProjectService | None = None,
) -> TurnContextAssembly:
    return TurnContextAssembly(
        context_builder=build_context_builder_node(memory_runtime_service=memory_runtime_service,
            project_service=project_service),
        router=build_router_node(agent_registry=agent_registry, tool_registry=tool_registry,
            model_registry=model_registry, skill_registry=skill_registry, skill_runtime_service=skill_runtime_service,
            mcp_runtime_service=mcp_runtime_service, memory_runtime_service=memory_runtime_service,
            test_case_embedding_service=test_case_embedding_service),
        permission_gate=build_permission_gate(permission_service=permission_service, tool_registry=tool_registry,
            durable_events=True),
        prompt_assembler=build_prompt_assembler_node(prompt_assembly_service=prompt_assembly_service,
            agent_registry=agent_registry, durable_events=True),
    )


def build_agent_graph(
    agent_registry: AgentRegistry,
    tool_registry: ToolRegistry,
    model_registry: ModelRegistry,
    skill_registry: SkillRegistry,
    skill_runtime_service: SkillRuntimeService,
    mcp_runtime_service: MCPRuntimeService,
    memory_runtime_service: MemoryRuntimeService | None,
    test_case_embedding_service: TestCaseEmbeddingService | None,
    permission_service: PermissionService,
    prompt_assembly_service: PromptAssemblyService,
    model_runtime_service: ModelRuntimeService,
    tool_runtime_service: ToolRuntimeService,
    runtime_control: RuntimeControlRegistry,
    tool_job_service: ToolJobService | None = None,
    tool_message_max_chars: int = 24000,
    safety_gate: SafetyGate | None = None,
    observability_service: LangSmithObservabilityAdapter | None = None,
    turn_context_assembly: TurnContextAssembly | None = None,
):
    context_assembly = turn_context_assembly or build_turn_context_assembly(
        agent_registry=agent_registry, tool_registry=tool_registry, model_registry=model_registry,
        skill_registry=skill_registry, skill_runtime_service=skill_runtime_service,
        mcp_runtime_service=mcp_runtime_service, memory_runtime_service=memory_runtime_service,
        test_case_embedding_service=test_case_embedding_service, permission_service=permission_service,
        prompt_assembly_service=prompt_assembly_service)

    def instrument(node_name: str, node):
        if observability_service is None:
            return node

        async def observed_node(state: AgentGraphState) -> AgentGraphState:
            context = TraceContext.from_graph_state(state)
            with observability_service.trace_node(
                context,
                node_name=node_name,
                inputs={"phase": node_name},
            ):
                result = node(state)
                if inspect.isawaitable(result):
                    return await result
                return result

        observed_node.__name__ = getattr(node, "__name__", node_name)
        return observed_node

    graph = StateGraph(AgentGraphState)
    graph.add_node(
        "context_builder",
        instrument(
            "context_builder",
            context_assembly.context_builder,
        ),
    )
    graph.add_node(
        "router",
        instrument("router", context_assembly.router),
    )
    graph.add_node("planner", instrument("planner", planner))
    graph.add_node(
        "permission_gate",
        instrument("permission_gate", context_assembly.permission_gate),
    )
    graph.add_node(
        "prompt_assembler",
        instrument("prompt_assembler", context_assembly.prompt_assembler),
    )
    graph.add_node(
        "model_invoker",
        instrument("model_invoker", build_model_invoker_node(
            model_runtime_service=model_runtime_service,
            tool_registry=tool_registry,
        )),
    )
    graph.add_node(
        "tool_executor",
        instrument("tool_executor", build_tool_executor_node(
            tool_registry=tool_registry,
            permission_service=permission_service,
            tool_runtime_service=tool_runtime_service,
            tool_job_service=tool_job_service,
            skill_registry=skill_registry,
            skill_runtime_service=skill_runtime_service,
            tool_message_max_chars=tool_message_max_chars,
            safety_gate=safety_gate,
            runtime_control=runtime_control,
        )),
    )
    graph.add_node(
        "finalizer",
        instrument("finalizer", build_finalizer_node(
            model_runtime_service=model_runtime_service,
        )),
    )
    graph.add_node("responder", instrument("responder", responder))

    graph.add_conditional_edges(
        START,
        route_graph_entry,
        {"context_builder": "context_builder", "model_invoker": "model_invoker"},
    )
    graph.add_edge("context_builder", "router")
    graph.add_edge("router", "planner")
    graph.add_edge("planner", "permission_gate")
    graph.add_edge("permission_gate", "prompt_assembler")
    graph.add_edge("prompt_assembler", "model_invoker")
    graph.add_conditional_edges(
        "model_invoker",
        route_after_model_invoker,
        {
            "tool_executor": "tool_executor",
            "finalizer": "finalizer",
        },
    )
    graph.add_edge("tool_executor", "finalizer")
    graph.add_edge("finalizer", "responder")
    graph.add_edge("responder", END)
    return graph.compile()
