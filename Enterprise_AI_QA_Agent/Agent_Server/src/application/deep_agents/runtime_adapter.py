from __future__ import annotations

from dataclasses import dataclass, field
from contextlib import aclosing, asynccontextmanager, nullcontext
import inspect
import logging
from pathlib import Path
import shutil
import tempfile
from typing import Any, Awaitable, Callable

from src.application.deep_agents.read_only_backend import (
    build_read_only_filesystem_backend,
)
from src.application.deep_agents.framework_transcript import (
    deserialize_messages,
)
from src.application.deep_agents.result_projection import (
    DeepAgentRuntimeError, DeepAgentRuntimeResult, project_deep_agent_result,
)
from src.application.models.framework_model_call_policy import FrameworkExecutionDeadlineExceeded
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.framework_transcript import uses_turn_context_assembly
from src.schemas.framework_summary import require_summary_coverage_version
from src.schemas.framework_transcript import SUMMARY_CONTEXT_RUNTIME_VERSION
from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset, FrameworkNativePause


@dataclass(frozen=True)
class DeepAgentRuntimeRequest:
    session_id: str
    turn_id: str
    trace_id: str
    model_key: str
    system_prompt: str
    messages: list[dict[str, Any]]
    framework_messages: list[dict[str, Any]] | None = None
    checkpoint_namespace: str | None = None
    context: dict[str, Any] = field(default_factory=dict)
    read_only_filesystem_enabled: bool = False
    read_only_max_file_size_mb: int = 10
    read_only_max_output_chars: int = 120000
    cognitive_planning_enabled: bool = False
    cognitive_subagents_enabled: bool = False
    max_subagent_calls_per_turn: int = 1
    subagent_model_call_limit: int = 6
    subagent_tool_call_limit: int = 12
    on_subagent_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None
    on_model_chunk: Callable[[str], Awaitable[None]] | None = None
    business_tools: list[Any] = field(default_factory=list)
    interrupt_on: dict[str, Any] = field(default_factory=dict)
    pause_probe: Callable[[], Awaitable[tuple[bool, str]]] | None = None
    resume: dict[str, Any] | None = None
    continue_from_checkpoint: bool = False
    completed_model_response: Any | None = None
    ready_model_call: Any | None = None
    resume_approval_checkpoint: dict[str, Any] | None = None
    structured_output_version: int | None = None
    summary_coverage_version: int | None = None
    subagent_pause_input: FrameworkPreparedGraphInputAsset | None = None
    resume_subagent_pause: FrameworkNativePause | None = None


ModelResolver = Callable[[str], Awaitable[Any]]
AgentFactory = Callable[..., Any]
DEEP_AGENT_RUN_NAME = "enterprise_ai_qa_agent.deep_agent_turn"
logger = logging.getLogger(__name__)


class DeepAgentRuntimeAdapter:
    """Small boundary around the official ``create_deep_agent`` harness.

    Framework-native filesystem and cognitive tools are configured here, while
    business tools arrive only as application-owned LangChain wrappers. The
    adapter never receives a Registry handler directly; ToolRuntime governance
    remains the execution owner.
    """

    def __init__(
        self,
        *,
        model_resolver: ModelResolver,
        agent_factory: AgentFactory | None = None,
        skill_registry: Any | None = None,
        checkpointer_factory: Callable | None = None,
        model_call_policy: Any | None = None,
    ) -> None:
        self._model_resolver = model_resolver
        self._agent_factory = agent_factory
        self._skill_registry = skill_registry
        self._checkpointer_factory = checkpointer_factory
        self._model_call_policy = model_call_policy

    @property
    def root_model_budget_source(self):
        """Freeze whether this invocation captures the original root ledger."""
        return "ledger" if self._model_call_policy is not None else "none"

    async def execute(self, request: DeepAgentRuntimeRequest) -> DeepAgentRuntimeResult:
        if not request.session_id or not request.turn_id or not request.model_key:
            raise DeepAgentRuntimeError(
                "Deep Agents runtime requires session_id, turn_id and model_key."
            )
        if (
            request.interrupt_on or request.resume is not None or request.continue_from_checkpoint
        ) and self._checkpointer_factory is None:
            raise DeepAgentRuntimeError("Governed Deep Agents HITL requires a checkpointer.")
        if request.pause_probe is not None and self._checkpointer_factory is None:
            raise DeepAgentRuntimeError("Cooperative Deep Agents pause requires a checkpointer.")
        if request.resume is not None and request.continue_from_checkpoint:
            raise DeepAgentRuntimeError("A checkpoint continuation cannot also submit a new decision.")
        if (request.completed_model_response is not None or request.ready_model_call is not None) and (
            not request.continue_from_checkpoint or self._model_call_policy is None):
            raise DeepAgentRuntimeError("A selected model response requires its governed checkpoint continuation.")
        checkpoint_context = (
            self._checkpointer_factory()
            if self._checkpointer_factory is not None
            else nullcontext(None)
        )
        async with checkpoint_context as checkpointer:
            execution_owner = getattr(checkpointer, "runtime_owner", None)
            require_summary_coverage_version(request.summary_coverage_version)
            if ((request.summary_coverage_version is not None)
                != (execution_owner is not None and execution_owner.binding.runtime_version == SUMMARY_CONTEXT_RUNTIME_VERSION)):
                raise DeepAgentRuntimeError("Native summary coverage differs from its bound runtime contract.")
            if execution_owner is not None:
                binding = execution_owner.binding
                if (binding.session_id != request.session_id or binding.turn_id != request.turn_id
                    or binding.checkpoint_namespace != request.checkpoint_namespace):
                    raise DeepAgentRuntimeError("Checkpoint owner does not match the runtime request binding.")
            if self._model_call_policy is not None and execution_owner is None:
                raise DeepAgentRuntimeError("Governed model calls require a captured checkpoint owner.")
            budget_context = (self._model_call_policy.execution_scope(execution_owner)
                if self._model_call_policy is not None else nullcontext())
            async with budget_context as execution_deadline:
                return await self._execute(request, checkpointer=checkpointer, execution_owner=execution_owner,
                    execution_deadline=execution_deadline)

    @asynccontextmanager
    async def open_native_reader(self, graph_input, *, source):
        """Build only the pinned official schema from original frozen topology.

        No upstream counterpart (checked: Deep Agents 0.7.13 graph.py schema
        composition, shared _configure_harness, v4 §8.2/§9.2): aget_state needs
        the original middleware channels, but no current model, files or Skills.
        Neither this source identity nor the returned reader grants execution.
        """
        from src.schemas.runtime_binding import RuntimeCheckpointSource

        source = RuntimeCheckpointSource.model_validate(source)
        original = _native_schema_input(graph_input, source)
        if self._checkpointer_factory is None:
            raise DeepAgentRuntimeError("Native reader requires its source-only checkpoint provider")
        async with self._checkpointer_factory(source=source) as saver:
            yield self.native_schema(original, source=source, saver=saver), saver

    def native_schema(self, graph_input, *, source, saver):
        """Same inert official schema for async inspection and atomic recheck."""
        from deepagents import create_deep_agent

        original = _native_schema_input(graph_input, source)
        flags = original.feature_flags
        model = _native_schema_model()
        options = self._native_harness_options(original, model)
        from langchain.agents.middleware import HumanInTheLoopMiddleware

        interrupt_on = {key: {"allowed_decisions": ["approve", "reject"]} for key in original.interrupt_tool_keys}
        if interrupt_on:
            options["middleware"].append(HumanInTheLoopMiddleware(interrupt_on=interrupt_on, interrupt_mode="per_call"))
        from src.schemas.framework_graph_input import FRAMEWORK_PAUSE_VERSION, FRAMEWORK_PAUSE_VERSION_KEY

        if original.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) == FRAMEWORK_PAUSE_VERSION:
            from src.application.deep_agents.native_pause import FrameworkPauseMiddleware, never_pause

            options["middleware"].append(FrameworkPauseMiddleware(turn_id=original.turn_id,
                pause_probe=never_pause))
        # Use the same official graph builder, not a projection of channel
        # names or a second Delta/reducer implementation. Model methods fail
        # closed and the source-only saver rejects every write.
        graph = create_deep_agent(model=model, tools=[], system_prompt=original.system_prompt,
            checkpointer=saver, interrupt_on=interrupt_on or None,
            **_structured_output_options(flags.get("structured_output_version")), **options)
        if flags["cognitive_subagents"]:
            graph.native_subagent_schema = lambda subagent_type: self.native_subagent_schema(
                original, source=source, subagent_type=subagent_type)
        return graph

    def native_subagent_schema(self, graph_input, *, source, subagent_type):
        """Rebuild a declared child graph for source-only native checkpoint reads."""
        from deepagents.middleware.subagents import create_sub_agent

        original = _native_schema_input(graph_input, source)
        if not original.feature_flags["cognitive_subagents"]:
            raise DeepAgentRuntimeError("Native subagent reader is unavailable for this frozen topology")
        model = _native_schema_model()
        options = self._native_harness_options(original, model)
        spec = next((item for item in options.get("subagents", []) if item["name"] == subagent_type), None)
        if spec is None:
            raise DeepAgentRuntimeError("Native subagent reader does not recognize the frozen child identity")
        return create_sub_agent(spec)

    def _native_harness_options(self, original, model):
        from src.schemas.framework_graph_input import FRAMEWORK_SUBAGENT_PAUSE_KEY

        flags = original.feature_flags
        harness_options = dict(read_only_filesystem_enabled=flags["read_only_filesystem"], read_only_max_file_size_mb=10,
            cognitive_planning_enabled=flags["cognitive_planning"], cognitive_subagents_enabled=flags["cognitive_subagents"])
        if original.harness_settings is not None:
            harness_options.update(original.harness_settings.adapter_options())
        options, _ = self._configure_harness(model, context=original.context, _schema_only=True, **harness_options)
        if FRAMEWORK_SUBAGENT_PAUSE_KEY in flags:
            from src.application.deep_agents.native_pause import never_pause

            _configure_subagent_pause(options, turn_id=original.turn_id, pause_probe=never_pause)
        return options

    async def _execute(
        self, request: DeepAgentRuntimeRequest, *, checkpointer: Any, execution_owner: Any,
        execution_deadline: Any,
    ) -> DeepAgentRuntimeResult:
        stage = _pilot_stage(request)
        native_terminal = None
        native_checkpoint_timestamp = None
        root_model_budget = None
        summary_values = None
        output_options = _structured_output_options(request.structured_output_version)
        subagent_graph = None
        if request.subagent_pause_input is not None:
            from src.schemas.framework_graph_input import FRAMEWORK_SUBAGENT_PAUSE_KEY, parse_graph_input_asset

            original = parse_graph_input_asset(request.subagent_pause_input)
            if (execution_owner is None or self._agent_factory is not None or request.pause_probe is None
                or FRAMEWORK_SUBAGENT_PAUSE_KEY not in original.feature_flags
                or original.runtime_preparation.identity.binding != execution_owner.binding
                or original.model_key != request.model_key or original.context != request.context
                or any(getattr(request, key) != value for key, value in original.harness_settings.adapter_options().items())):
                raise DeepAgentRuntimeError("Framework subagent pause requires its original bound harness.")
            subagent_graph = self.native_schema(original, source=checkpointer.runtime_source, saver=checkpointer)
        elif request.resume_subagent_pause is not None:
            raise DeepAgentRuntimeError("Framework subagent pause resume requires its original graph input.")
        try:
            model = await self._model_resolver(request.model_key)
            cleanup = None
            if self._agent_factory is None:
                harness_kwargs, cleanup = self._configure_harness(
                    model,
                    read_only_filesystem_enabled=request.read_only_filesystem_enabled,
                    read_only_max_file_size_mb=request.read_only_max_file_size_mb,
                    read_only_max_output_chars=request.read_only_max_output_chars,
                    cognitive_planning_enabled=request.cognitive_planning_enabled,
                    cognitive_subagents_enabled=request.cognitive_subagents_enabled,
                    max_subagent_calls_per_turn=request.max_subagent_calls_per_turn,
                    subagent_model_call_limit=request.subagent_model_call_limit,
                    subagent_tool_call_limit=request.subagent_tool_call_limit,
                    context=request.context,
                )
            else:
                harness_kwargs = {}
            if self._model_call_policy is not None:
                from src.application.deep_agents.model_call_middleware import configure_model_policy

                harness_kwargs = configure_model_policy(harness_kwargs, policy=self._model_call_policy,
                    owner=execution_owner, model=model, model_key=request.model_key,
                    completed_response=request.completed_model_response, ready_call=request.ready_model_call)
            if request.interrupt_on:
                try:
                    from langchain.agents.middleware import HumanInTheLoopMiddleware
                except ImportError as exc:
                    raise DeepAgentRuntimeError(
                        "Deep Agents governed HITL requires LangChain HumanInTheLoopMiddleware."
                    ) from exc
                # create_deep_agent installs its own batched middleware when
                # interrupt_on is present. Passing the same middleware name
                # replaces that default with the required per-call policy.
                harness_kwargs = {
                    **harness_kwargs,
                    "middleware": [
                        *list(harness_kwargs.get("middleware") or []),
                        HumanInTheLoopMiddleware(
                            interrupt_on=request.interrupt_on,
                            interrupt_mode="per_call",
                        ),
                    ],
                }
            if request.pause_probe is not None:
                from src.application.deep_agents.native_pause import FrameworkPauseMiddleware

                if subagent_graph is not None:
                    _configure_subagent_pause(harness_kwargs, turn_id=request.turn_id, pause_probe=request.pause_probe)
                harness_kwargs = {
                    **harness_kwargs,
                    "middleware": [*list(harness_kwargs.get("middleware") or []),
                        FrameworkPauseMiddleware(turn_id=request.turn_id, pause_probe=request.pause_probe)],
                }
            factory = self._resolve_factory()
            # Business tools are already wrapped by LangChainToolAdapter and
            # therefore enter the application's governance boundary.
            try:
                agent = factory(
                    model=model,
                    tools=list(request.business_tools),
                    system_prompt=request.system_prompt,
                    checkpointer=checkpointer,
                    interrupt_on=request.interrupt_on or None,
                    **output_options,
                    **harness_kwargs,
                )
                invoke_input: Any
                if request.continue_from_checkpoint:
                    invoke_input = None
                elif request.resume is not None:
                    from langgraph.types import Command

                    invoke_input = Command(resume=request.resume)
                else:
                    input_messages: list[Any] = list(request.messages)
                    if request.framework_messages:
                        input_messages = deserialize_messages(request.framework_messages)
                    invoke_input = {"messages": input_messages}
                configurable = {"thread_id": request.turn_id}
                if request.checkpoint_namespace and execution_owner is None:
                    configurable["checkpoint_ns"] = request.checkpoint_namespace
                invoke_config = {
                    "configurable": configurable,
                    "run_name": DEEP_AGENT_RUN_NAME,
                    "metadata": {
                        "session_id": request.session_id,
                        "turn_id": request.turn_id,
                        "trace_id": request.trace_id,
                        "harness": "deepagents",
                    },
                }
                from src.application.runtime.framework_graph_invocation import invoke_and_audit_framework_graph

                outcome = await invoke_and_audit_framework_graph(agent=agent, invoke_input=invoke_input,
                    invoke_config=invoke_config, checkpointer=checkpointer, execution_owner=execution_owner,
                    model_call_policy=self._model_call_policy, execution_deadline=execution_deadline,
                    approval_checkpoint_pause_enabled=request.context.get("framework_approval_checkpoint_pause_version") == 1,
                    pause_probe=request.pause_probe, resume_approval_checkpoint=request.resume_approval_checkpoint,
                    subagent_pause_graph=subagent_graph, resume_subagent_pause=request.resume_subagent_pause,
                    invoke_with_events=(lambda options: _invoke_with_subagent_events(agent, invoke_input, invoke_config,
                        on_event=request.on_subagent_event, on_model_chunk=request.on_model_chunk,
                        persistence_options=options))
                        if request.cognitive_subagents_enabled or request.on_model_chunk is not None else None)
                result, subagent_events, native_interrupts = outcome.values, outcome.subagent_events, outcome.native_interrupts
                root_model_budget = outcome.root_model_budget
                if outcome.native_terminal is not None:
                    terminal = outcome.native_terminal
                    native_terminal = terminal.proof.model_dump(mode="json")
                    native_checkpoint_timestamp = terminal.checkpoint_timestamp
                    summary_values = terminal.values
            finally:
                if cleanup is not None:
                    cleanup()
        except (DeepAgentRuntimeError, FrameworkMessageStageRecoveryRequired, ContinuationLeaseLostError,
                FrameworkExecutionDeadlineExceeded):
            raise
        except Exception as exc:
            raise DeepAgentRuntimeError(
                f"Deep Agents execution failed at the {stage} boundary: "
                f"{exc.__class__.__name__}: {str(exc)[:240]}"
            ) from exc

        projected = project_deep_agent_result(
            result,
            stage=stage,
            subagent_events=subagent_events,
            native_interrupts=native_interrupts,
            native_terminal=native_terminal,
            native_checkpoint_timestamp=native_checkpoint_timestamp,
            root_model_budget=root_model_budget,
            structured_output_version=request.structured_output_version,
            summary_coverage_version=request.summary_coverage_version,
            summary_values=summary_values,
            native_pause=outcome.native_pause,
        )
        if request.summary_coverage_version is not None and not projected.interrupts and outcome.native_pause is None:
            coverage = projected.metadata["native_summary_coverage"]
            logger.info("framework_native_summary_coverage_captured", extra={
                "binding_id": execution_owner.binding.binding_id,
                "covered_message_count": len(coverage["covered_message_ids"]) if coverage is not None else 0,
                "summary_coverage_version": request.summary_coverage_version})
        return projected

    def _resolve_factory(self) -> AgentFactory:
        if self._agent_factory is not None:
            return self._agent_factory
        try:
            from deepagents import create_deep_agent
        except ImportError as exc:
            raise DeepAgentRuntimeError(
                "Deep Agents pilot is enabled but the optional 'deepagents' "
                "package is not installed in this environment."
            ) from exc
        return create_deep_agent

    def _configure_harness(
        self,
        model: Any,
        *,
        read_only_filesystem_enabled: bool,
        read_only_max_file_size_mb: int,
        context: dict[str, Any],
        read_only_max_output_chars: int = 120000,
        cognitive_planning_enabled: bool = False,
        cognitive_subagents_enabled: bool = False,
        max_subagent_calls_per_turn: int = 1,
        subagent_model_call_limit: int = 6,
        subagent_tool_call_limit: int = 12,
        _schema_only: bool = False,
    ) -> tuple[dict[str, Any], Any | None]:
        """Configure the official harness without bypassing project governance.

        ``create_deep_agent(..., tools=[])`` is additive.  Without an explicit
        HarnessProfile it still exposes filesystem and ``task`` tools, which
        would bypass this application's ToolRuntime governance.
        """
        try:
            from deepagents import (
                GeneralPurposeSubagentProfile,
                HarnessProfile,
                register_harness_profile,
            )
            from deepagents.middleware._tool_exclusion import _ToolExclusionMiddleware
        except ImportError as exc:
            raise DeepAgentRuntimeError(
                "Deep Agents DA-E1 requires HarnessProfile support to hide "
                "its built-in filesystem and subagent tools."
            ) from exc

        excluded_tools = {
            "write_file",
            "edit_file",
            "delete",
            "execute",
        }
        if not cognitive_subagents_enabled:
            excluded_tools.add("task")
        if not read_only_filesystem_enabled:
            excluded_tools.update({"ls", "read_file", "glob", "grep"})
        profile = HarnessProfile(
            general_purpose_subagent=GeneralPurposeSubagentProfile(enabled=False),
        )
        providers = {"openai"}
        get_ls_params = getattr(model, "_get_ls_params", None)
        if callable(get_ls_params):
            try:
                provider = get_ls_params().get("ls_provider")
            except Exception:
                provider = None
            if provider:
                providers.add(str(provider))
        for provider in providers:
            register_harness_profile(provider, profile)

        # Deep Agents 0.7.13 registrations union excluded tool names globally.
        # Only the invariant GP setting belongs in that registry. Use the
        # pinned upstream exclusion implementation per graph so a previous
        # Turn cannot disable capabilities explicitly enabled by this Turn.
        planning_middleware = [_ToolExclusionMiddleware(excluded=frozenset(excluded_tools))]
        if cognitive_planning_enabled:
            try:
                from langchain.agents.middleware import TodoListMiddleware
            except ImportError as exc:
                raise DeepAgentRuntimeError(
                    "Deep Agents DA-E3 cognitive planning requires TodoListMiddleware."
                ) from exc
            planning_middleware.append(TodoListMiddleware())

        subagent_kwargs: dict[str, Any] = {}
        if cognitive_subagents_enabled:
            if not read_only_filesystem_enabled:
                raise DeepAgentRuntimeError(
                    "DA-E3 cognitive subagents require the governed read-only filesystem."
                )
            try:
                from langchain.agents.middleware import ToolCallLimitMiddleware
            except ImportError as exc:
                raise DeepAgentRuntimeError(
                    "Deep Agents DA-E3 subagents require ToolCallLimitMiddleware."
                ) from exc
            planning_middleware.append(
                ToolCallLimitMiddleware(
                    tool_name="task",
                    # thread_id is the original Turn. SDK run counters are
                    # UntrackedValue and reset on approval/graph continuation;
                    # the already-persisted thread counter must cap those runs.
                    thread_limit=max(1, int(max_subagent_calls_per_turn)),
                    run_limit=max(1, int(max_subagent_calls_per_turn)),
                    exit_behavior="continue",
                )
            )
            logger.info("framework_cognitive_limits_configured", extra={
                "max_subagent_calls_per_turn": max(1, int(max_subagent_calls_per_turn)),
                "subagent_model_call_limit": max(1, int(subagent_model_call_limit)),
                "subagent_tool_call_limit": max(1, int(subagent_tool_call_limit)),
                "counter_scope": "official_thread_channels", "schema_only": _schema_only})

        if not read_only_filesystem_enabled:
            return ({"middleware": planning_middleware} if planning_middleware else {}), None

        if not _schema_only:
            project_root = _project_root_from_context(context)
            if not project_root:
                raise DeepAgentRuntimeError(
                    "DA-E2 read-only filesystem requires an explicit local project_root."
                )
            try:
                root = Path(project_root).expanduser().resolve(strict=True)
            except (OSError, RuntimeError) as exc:
                raise DeepAgentRuntimeError(
                    f"DA-E2 project_root is not a readable local directory: {project_root}"
                ) from exc
            if not root.is_dir():
                raise DeepAgentRuntimeError(
                    f"DA-E2 project_root is not a directory: {root}"
                )

        try:
            from deepagents.backends import CompositeBackend, FilesystemBackend
            from deepagents import FilesystemPermission
            from deepagents.middleware import FilesystemMiddleware, SkillsMiddleware
            from langchain.agents.middleware import (
                ModelCallLimitMiddleware,
                ToolCallLimitMiddleware,
            )
        except ImportError as exc:
            raise DeepAgentRuntimeError(
                "DA-E2 read-only filesystem requires Deep Agents filesystem APIs."
            ) from exc

        permissions = [
            FilesystemPermission(
                operations=["read", "write"],
                paths=[
                    path
                    for pattern in (
                        "/.env",
                        "/.env.*",
                        "/**/.env",
                        "/**/.env.*",
                        "/**/*credentials*",
                        "/**/*secret*",
                        "/**/*.pem",
                        "/**/*.key",
                    )
                    for path in (pattern, f"{pattern}/**")
                ],
                mode="deny",
            )
        ]
        # The pinned middleware matches complete paths; a denied directory's
        # children need the same explicit policy. Both root and researcher
        # reuse this list, including recursive ls/glob/grep result filtering.
        logger.info("framework_filesystem_permissions_configured", extra={
            "permission_pattern_count": len(permissions[0].paths)})
        if _schema_only:
            from deepagents.backends.protocol import BackendProtocol

            # FilesystemMiddleware selects FilesystemState only for StateBackend
            # (or a Composite containing one). Original project/Skills backends
            # are physical, so an inert base protocol preserves AgentState and
            # exposes no file implementation. StateBackend would add a channel.
            project_backend = BackendProtocol()
        else:
            project_backend = build_read_only_filesystem_backend(
                root,
                max_file_size_mb=read_only_max_file_size_mb,
                max_output_chars=read_only_max_output_chars,
                read_denied_paths=tuple(permissions[0].paths),
            )
        backend = project_backend
        middleware = [
            *planning_middleware,
            FilesystemMiddleware(
                backend=backend,
                tools=["read_file", "ls", "glob", "grep"],
                _permissions=permissions,
            )
        ]
        if cognitive_subagents_enabled:
            subagent_kwargs = {
                "subagents": [
                    {
                        "name": "code-review-researcher",
                        "description": (
                            "Inspect multiple project files for one bounded code-review "
                            "question and return concise evidence with file paths."
                        ),
                        "system_prompt": (
                            "You are a bounded code-review evidence researcher. Use only "
                            "the provided read-only filesystem tools. Do not delegate, "
                            "execute commands, modify files, or call business tools. Return "
                            "only concise findings with concrete file paths."
                        ),
                        "model": model,
                        "tools": [],
                        "middleware": [
                            FilesystemMiddleware(
                                backend=backend,
                                tools=["read_file", "ls", "glob", "grep"],
                                _permissions=permissions,
                            ),
                            ModelCallLimitMiddleware(
                                thread_limit=max(1, int(subagent_model_call_limit)),
                                run_limit=max(1, int(subagent_model_call_limit)),
                                exit_behavior="end",
                            ),
                            ToolCallLimitMiddleware(
                                thread_limit=max(1, int(subagent_tool_call_limit)),
                                run_limit=max(1, int(subagent_tool_call_limit)),
                                exit_behavior="end",
                            ),
                        ],
                    }
                ]
            }
        cleanup = None
        skill_keys = context.get("skill_keys")
        if skill_keys and not uses_turn_context_assembly(context):
            if not _schema_only:
                if self._skill_registry is None:
                    raise DeepAgentRuntimeError(
                        "DA-E2 skill_keys were supplied but no SkillRegistry is configured."
                    )
                selected_keys = [str(item).strip() for item in skill_keys if str(item).strip()]
                selected = self._skill_registry.get_many(selected_keys)
                if len(selected) != len(set(selected_keys)):
                    raise DeepAgentRuntimeError(
                        "DA-E2 skill_keys contain an unknown or disabled SkillRegistry key."
                    )
                staging = tempfile.TemporaryDirectory(prefix="deepagents-skills-")
                staging_root = Path(staging.name)
                for descriptor in selected:
                    source = (self._skill_registry.skills_root / descriptor.key).resolve()
                    if not source.is_dir() or not (source / "SKILL.md").is_file():
                        staging.cleanup()
                        raise DeepAgentRuntimeError(
                            f"DA-E2 SkillRegistry entry has no valid SKILL.md: {descriptor.key}"
                        )
                    shutil.copytree(source, staging_root / descriptor.key)
                skill_backend = FilesystemBackend(
                    root_dir=staging_root,
                    virtual_mode=True,
                    max_file_size_mb=read_only_max_file_size_mb,
                )
                backend = CompositeBackend(
                    default=project_backend,
                    routes={"/skills/": skill_backend},
                )
                cleanup = staging.cleanup
            middleware = [
                *planning_middleware,
                FilesystemMiddleware(
                    backend=backend,
                    tools=["read_file", "ls", "glob", "grep"],
                    _permissions=permissions,
                ),
                SkillsMiddleware(backend=backend, sources=["/skills/"]),
            ]
        return {
            "backend": backend,
            "middleware": middleware,
            **subagent_kwargs,
        }, cleanup


def _configure_subagent_pause(options, *, turn_id, pause_probe):
    from src.application.deep_agents.native_pause import FrameworkPauseMiddleware

    for spec in options["subagents"]:
        spec["middleware"].append(FrameworkPauseMiddleware(turn_id=turn_id, pause_probe=pause_probe))


def _native_schema_input(graph_input, source):
    """Validate frozen topology before any source-only store or model I/O."""
    from src.schemas.framework_graph_input import (
        FRAMEWORK_PAUSE_VERSION, FRAMEWORK_PAUSE_VERSION_KEY, FrameworkPreparedGraphInputAsset,
        FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY, FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY, FRAMEWORK_SUBAGENT_PAUSE_KEY,
    )
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    original = FrameworkPreparedGraphInputAsset.model_validate(graph_input)
    source = RuntimeCheckpointSource.model_validate(source)
    if original.runtime_kind != source.binding.runtime_kind:
        raise DeepAgentRuntimeError("Deep Agents native schema runtime kind differs from its original source")
    if original.runtime_preparation.identity.binding != source.binding:
        raise DeepAgentRuntimeError("Native reader schema differs from its original source binding")
    flags = original.feature_flags
    topology = {"read_only_filesystem", "cognitive_planning", "cognitive_subagents", "governed_tools"}
    if (set(flags) - topology - {"tool_projection_version", "verification_projection_version", "result_projection_version",
        "terminal_event_projection_version", "structured_output_version", "summary_coverage_version", "harness_settings_version",
        FRAMEWORK_PAUSE_VERSION_KEY, FRAMEWORK_SUBAGENT_PAUSE_KEY, FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY,
        FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY}
        or any(type(flags.get(key)) is not bool for key in topology)):
        raise DeepAgentRuntimeError("Native reader does not support the original harness schema flags")
    if FRAMEWORK_PAUSE_VERSION_KEY in flags and (
        original.schema_version != 2 or type(flags[FRAMEWORK_PAUSE_VERSION_KEY]) is not int
        or flags[FRAMEWORK_PAUSE_VERSION_KEY] != FRAMEWORK_PAUSE_VERSION
    ):
        raise DeepAgentRuntimeError("Native reader does not support the original framework pause topology")
    return original


def _structured_output_options(version):
    from src.schemas.framework_cognitive_result import FrameworkCognitiveResult, require_structured_output_version

    if require_structured_output_version(version) is None:
        return {}
    from langchain.agents.structured_output import ToolStrategy

    # Fixed validated type, not a raw JSON schema (which the pinned SDK returns
    # without validation). No implicit parser retry/extra model request.
    return {"response_format": ToolStrategy(FrameworkCognitiveResult, handle_errors=False)}


def _native_schema_model():
    from langchain_core.language_models.chat_models import BaseChatModel

    class NativeSchemaModel(BaseChatModel):
        @property
        def _llm_type(self):
            return "checkpoint-schema-only"

        def _generate(self, *args, **kwargs):
            raise PermissionError("Native checkpoint schema models cannot generate responses")

        def bind_tools(self, *args, **kwargs):
            raise PermissionError("Native checkpoint schema models cannot execute tools")

    return NativeSchemaModel()


def _project_root_from_context(context: dict[str, Any]) -> str:
    direct = str(context.get("project_root") or context.get("root_path") or "").strip()
    if direct:
        return direct
    source = context.get("project_source")
    if isinstance(source, dict):
        source_type = str(source.get("source_type") or "local").strip().lower()
        if source_type == "local":
            return str(source.get("root_path") or "").strip()
    return ""


def _pilot_stage(request: DeepAgentRuntimeRequest) -> str:
    if request.business_tools or request.interrupt_on or request.resume:
        return "DA-E4"
    if request.cognitive_planning_enabled or request.cognitive_subagents_enabled:
        return "DA-E3"
    if request.read_only_filesystem_enabled:
        return "DA-E2"
    return "DA-E1"


async def _invoke_with_subagent_events(
    agent: Any,
    invoke_input: Any,
    invoke_config: dict[str, Any],
    *,
    on_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None,
    persistence_options: dict[str, Any],
    on_model_chunk: Callable[[str], Awaitable[None]] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """ACK audit callbacks inside SDK execution; use v2 only for graph output.

    The event stream is a queued observer, not execution backpressure. The
    pinned core AsyncCallbackManager and BaseTool.arun await these handlers
    before starting a task or returning its result to the parent graph.
    """
    from langchain_core.callbacks import AsyncCallbackHandler
    from langchain_core.runnables.config import merge_configs
    from langchain.agents.middleware.internal_call_transformer import internal_call_metadata, INTERNAL_CALL_METADATA_KEY

    result: dict[str, Any] | None = None
    projected: list[dict[str, Any]] = []
    active_runs: dict[str, dict[str, str]] = {}
    root_model_runs: set[str] = set()
    interrupts: dict[str, Any] = {}
    context = invoke_config.get("metadata") or {}
    audit_scope = {"session_id": context.get("session_id"), "turn_id": context.get("turn_id"),
        "event_source": "sdk_execution_callbacks"}
    logger.info("deep_agent_subagent_audit_bound", extra={**audit_scope,
        "ack_required": on_event is not None, "durability": persistence_options.get("durability", "none")})
    if on_model_chunk is not None:
        logger.info("deep_agent_root_stream_bound", extra=audit_scope)

    class SubagentAuditCallbacks(AsyncCallbackHandler):
        raise_error = True
        run_inline = True

        async def on_chat_model_start(self, serialized, messages, *, run_id, metadata=None, **kwargs):
            if on_model_chunk is None:
                return
            metadata = metadata or {}
            namespace = metadata.get("langgraph_checkpoint_ns")
            # Pinned SDK root model nodes have one namespace segment; named
            # subgraphs add '|'. The official internal marker excludes summary
            # calls even when they inherit the root node's metadata.
            if (metadata.get("langgraph_node") == "model" and isinstance(namespace, str)
                and "|" not in namespace and metadata.get(INTERNAL_CALL_METADATA_KEY)
                != internal_call_metadata()[INTERNAL_CALL_METADATA_KEY]):
                root_model_runs.add(str(run_id))

        async def on_llm_new_token(self, token, *, run_id, chunk=None, **kwargs):
            if str(run_id) not in root_model_runs:
                return
            # BaseMessage.text in the pinned core selects text blocks, excluding
            # reasoning and tool-argument fragments. Do not stringify content.
            text = str(chunk.message.text) if chunk is not None else token
            if text:
                try:
                    await on_model_chunk(text)
                except Exception as exc:
                    logger.warning("deep_agent_root_stream_rejected", extra={**audit_scope,
                        "error_type": type(exc).__name__})
                    raise

        async def on_llm_end(self, response, *, run_id, **kwargs):
            root_model_runs.discard(str(run_id))

        async def on_llm_error(self, error, *, run_id, **kwargs):
            root_model_runs.discard(str(run_id))

        async def emit(self, event_type, run_id, parent_run_id):
            identity = active_runs[str(run_id)]
            item = {"type": event_type, **identity, "run_id": str(run_id),
                "parent_run_id": str(parent_run_id or "")}
            try:
                if on_event is not None:
                    pending = on_event(item)
                    if inspect.isawaitable(pending):
                        await pending
            except Exception as exc:
                logger.warning("deep_agent_subagent_audit_rejected", extra={**audit_scope,
                    "event_type": event_type, "run_id": item["run_id"], "parent_run_id": item["parent_run_id"],
                    "error_type": type(exc).__name__})
                raise
            projected.append(item)
            logger.debug("deep_agent_subagent_audit_acked", extra={**audit_scope,
                "event_type": event_type, "run_id": item["run_id"], "parent_run_id": item["parent_run_id"]})

        async def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None,
                                metadata=None, **kwargs):
            if (kwargs.get("name") or (serialized or {}).get("name")) != "task":
                return
            metadata = metadata or {}
            checkpoint_namespace = metadata.get("langgraph_checkpoint_ns")
            native_path = metadata.get("langgraph_path")
            tool_call_id = kwargs.get("tool_call_id")
            if (not isinstance(checkpoint_namespace, str)
                or not isinstance(native_path, (tuple, list)) or not tool_call_id):
                raise ValueError("Deep Agents task callback has no original LangGraph task identity")
            from langgraph.pregel._algo import task_path_str

            active_runs[str(run_id)] = {
                "name": (str(inputs.get("subagent_type") or "").strip()
                    if isinstance(inputs, dict) else ""),
                "tool_call_id": str(tool_call_id),
                "checkpoint_namespace": checkpoint_namespace,
                "task_path": task_path_str(tuple(native_path)),
            }
            await self.emit("started", run_id, parent_run_id)

        async def on_tool_end(self, output, *, run_id, parent_run_id=None, **kwargs):
            if str(run_id) in active_runs:
                await self.emit("completed", run_id, parent_run_id)
                active_runs.pop(str(run_id))

        async def on_tool_error(self, error, *, run_id, parent_run_id=None, **kwargs):
            if str(run_id) in active_runs:
                from langgraph.errors import GraphInterrupt

                await self.emit("paused" if isinstance(error, GraphInterrupt) else "failed",
                    run_id, parent_run_id)
                active_runs.pop(str(run_id))

    config = merge_configs(invoke_config, {"callbacks": [SubagentAuditCallbacks()]})
    async with aclosing(agent.astream_events(
        invoke_input,
        config=config,
        version="v2",
        stream_mode=["updates", "values"],
        **persistence_options,
    )) as events:
        async for event in events:
            event_type = str(event.get("event") or "")
            event_name = str(event.get("name") or "").strip()
            data = event.get("data") or {}
            if event_type == "on_chain_stream" and event_name == DEEP_AGENT_RUN_NAME and not event.get("parent_ids"):
                chunk = data.get("chunk")
                if isinstance(chunk, tuple) and len(chunk) == 2:
                    mode, payload = chunk
                    if mode == "values" and isinstance(payload, dict):
                        result = payload
                    elif mode == "updates" and isinstance(payload, dict):
                        for interruption in payload.get("__interrupt__", []):
                            interrupts[interruption.id] = interruption
            if event_type == "on_chain_end" and event_name == DEEP_AGENT_RUN_NAME and not event.get("parent_ids"):
                output = (event.get("data") or {}).get("output")
                if isinstance(output, dict):
                    result = output
    if result is None:
        raise DeepAgentRuntimeError(
            "Deep Agents subagent event stream ended without a final graph state."
        )
    if interrupts:
        result = {**result, "__interrupt__": list(interrupts.values())}
    return result, projected
