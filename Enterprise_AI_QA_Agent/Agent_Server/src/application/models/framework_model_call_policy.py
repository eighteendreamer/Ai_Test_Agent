"""Shared request lifecycle for model callers with a captured framework owner."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from contextlib import asynccontextmanager, nullcontext
from importlib.metadata import version
from typing import Any, Awaitable, Callable
from uuid import uuid4

from langchain_core.messages import AIMessage, messages_from_dict, messages_to_dict
from pydantic import TypeAdapter

from src.application.model_clients.http_observation import (
    current_provider_call_observation, observe_provider_call,
)
from src.schemas.framework_model_call import FrameworkModelCallIntent, FrameworkModelUsage
from src.schemas.model_config import ModelConfigRecord, ModelInvocationRequest, ModelInvocationResult, model_invocation_parameters
from src.runtime.postgres_framework_model_calls import FrameworkModelBudgetExceeded, FrameworkModelRecoveryRequired


logger = logging.getLogger(__name__)


def graph_branch_lineage(*, branch_name: str | None, checkpoint_namespace: str) -> tuple[str, str | None]:
    """Derive deterministic branch and parent identities from the SDK namespace."""
    if branch_name is None:
        return "root", None
    parent_namespace = checkpoint_namespace.rsplit("|", 1)[0]
    branch_id = "subagent-" + hashlib.sha256(
        canonical_model_input([branch_name, parent_namespace])
    ).hexdigest()
    if "|" in parent_namespace:
        parent_branch_id = "nested-parent-" + hashlib.sha256(
            canonical_model_input([parent_namespace])
        ).hexdigest()
    else:
        parent_branch_id = "root"
    return branch_id, parent_branch_id


def graph_model_checkpoint_namespace(*, checkpoint_namespace: str, task_id: str) -> str:
    """Map a model ExecutionInfo position to its owning graph checkpoint namespace.

    LangGraph 1.2.12 stores model-task writes under the task's parent namespace;
    ExecutionInfo adds the executing node and task ID as its final component.
    """
    if not task_id or not checkpoint_namespace or any(not part for part in checkpoint_namespace.split("|")):
        raise ValueError("Model execution position requires a complete native namespace and task ID")
    suffix = f"|model:{task_id}"
    if checkpoint_namespace == f"model:{task_id}":
        return ""
    if not checkpoint_namespace.endswith(suffix):
        raise ValueError("Model execution namespace does not end with its exact model task identity")
    return checkpoint_namespace[:-len(suffix)]


class FrameworkExecutionDeadlineExceeded(TimeoutError):
    """Root wall-clock expiry, not an inner model/tool timeout or stop receipt."""

    def __init__(self, binding_id, root_model_budget):
        self.binding_id = binding_id
        self.root_model_budget = root_model_budget
        super().__init__("Framework root execution deadline exhausted")


def canonical_model_input(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _graph_model_input(messages, tools, options, fingerprint):
    material = {"messages": messages_to_dict(messages), "tools": tools, "options": options,
        "configuration_fingerprint": fingerprint}
    archive = canonical_model_input(material)
    # Locked LangChain ToolMessage and all four SDK converters keep artifact
    # out of model input. Retain its null slot and all other fields in the
    # estimate; only the separately archived original binds evidence/replay.
    visible = [({**row, "data": {**row["data"], "artifact": None}}
        if row["type"] == "tool" and row["data"].get("artifact") is not None else row)
        for row in material["messages"]]
    size = len(canonical_model_input({**material, "messages": visible})) if visible != material["messages"] else len(archive)
    return archive, size + 1024


def model_config_fingerprint(config: ModelConfigRecord) -> str:
    return hashlib.sha256(canonical_model_input(model_invocation_parameters(config))).hexdigest()


def graph_model_logical_call_id(binding, *, branch_id, checkpoint_namespace, task_id, purpose):
    return hashlib.sha256(canonical_model_input(["graph-position-v1", binding.binding_id, branch_id,
        checkpoint_namespace, task_id, purpose])).hexdigest()


def dto_call_contract(binding, fingerprint, request, options):
    """The same frozen input/position for initial sends and recovery admission."""
    for field, identity in (("session_id", binding.session_id), ("turn_id", binding.turn_id)):
        if request.trace_context.get(field, identity) != identity:
            raise ValueError("Governed DTO model identity does not match the captured owner")
    position = request.trace_context.get("logical_call_id")
    if not position:
        raise ValueError("Governed DTO model invocation requires a durable call position")
    envelope = canonical_model_input({"request": request.model_dump(mode="json", exclude={"trace_context"}),
        "options": options, "configuration_fingerprint": fingerprint})
    logical = hashlib.sha256(canonical_model_input(["dto-position-v1", binding.binding_id, position])).hexdigest()
    return envelope, logical


def model_usage(value) -> FrameworkModelUsage | None:
    # ModelResponse may include a structured-output ToolMessage. Only the
    # provider's AI messages carry usage; never infer usage from display text.
    messages = value.result if hasattr(value, "result") else [value]
    ai = [message for message in messages if isinstance(message, AIMessage)]
    if not ai or any(message.usage_metadata is None for message in ai):
        return None
    return FrameworkModelUsage(**{name: sum(message.usage_metadata[name] for message in ai)
        for name in ("input_tokens", "output_tokens", "total_tokens")})


def decode_completed_graph_response(payload, usage):
    """Decode the original application codec; this grants no execution rights."""
    from langchain.agents.middleware.types import ModelResponse

    if (payload.get("kind") != "langchain_messages"
        or payload.get("serializer") != {
            "name": "langchain.messages_to_dict", "version": version("langchain-core")}):
        raise ValueError("Completed graph response serializer is unsupported")
    data = payload.get("data")
    if (not isinstance(data, dict) or set(data) != {"messages", "structured_response"}
        or not isinstance(data["messages"], list)):
        raise ValueError("Completed graph response data is unsupported")
    restored_messages = messages_from_dict(data["messages"])
    if TypeAdapter(list).dump_python(messages_to_dict(restored_messages), mode="json") != data["messages"]:
        raise ValueError("Completed graph response contains unsupported message data")
    result = ModelResponse(result=restored_messages, structured_response=data["structured_response"])
    if model_usage(result) != usage:
        raise ValueError("Completed graph response usage differs from its settled ledger")
    return result


def completed_observed_model_response(observation, error):
    """Recover only ToolStrategy's local validation error for its exact native response."""
    from langchain.agents.structured_output import StructuredOutputValidationError

    if isinstance(error, asyncio.CancelledError) or not isinstance(error, StructuredOutputValidationError):
        return None
    if (observation is None or observation.request_attempt_count != 1 or not observation.response_complete
        or not isinstance(observation.response_status_code, int)
        or not 200 <= observation.response_status_code < 300 or len(observation.model_responses) != 1):
        return None
    message, = observation.model_responses
    return message if isinstance(message, AIMessage) and message == error.ai_message else None


def dto_model_usage(result, *, transport: str) -> FrameworkModelUsage | None:
    """Read complete native counters; missing facts retain the reservation."""
    usage = result.response_summary.get("usage")
    if not isinstance(usage, dict):
        return None
    if transport == "google_gemini_generate_content":
        keys = ("promptTokenCount", "candidatesTokenCount", "totalTokenCount")
    elif "prompt_tokens" in usage:
        keys = ("prompt_tokens", "completion_tokens", "total_tokens")
    else:
        keys = ("input_tokens", "output_tokens", "total_tokens")
    # Anthropic omits total and reports cache input separately. The native
    # client preserves these fields; LangChain's normalized usage has total.
    native_anthropic = transport == "anthropic_messages" and "total_tokens" not in usage
    required = keys[:2] if native_anthropic else keys
    if any(type(usage.get(key)) is not int or usage[key] < 0 for key in required):
        return None
    input_tokens, output_tokens = (usage[key] for key in keys[:2])
    if native_anthropic:
        cached = [usage[key] if usage.get(key) is not None else 0
            for key in ("cache_read_input_tokens", "cache_creation_input_tokens")]
        if any(type(value) is not int or value < 0 for value in cached):
            return None
        input_tokens += sum(cached)
    total_tokens = input_tokens + output_tokens if native_anthropic else usage[keys[2]]
    if total_tokens < input_tokens + output_tokens:
        return None
    return FrameworkModelUsage(input_tokens=input_tokens, output_tokens=output_tokens, total_tokens=total_tokens)


class FrameworkModelCallPolicy:
    def __init__(self, *, calls, model_config_resolver: Callable[[str], ModelConfigRecord | None], evidence=None):
        self._calls = calls
        self._model_config_resolver = model_config_resolver
        self._evidence = evidence

    def model_transport(self, model_key: str) -> str:
        """Use the same configured protocol for the physical observer and intent."""
        config = self._model_config_resolver(model_key)
        if config is None:
            raise ValueError("Governed model configuration is unavailable")
        return config.transport

    @asynccontextmanager
    async def execution_scope(self, owner, *, before_execution: bool = False):
        """Bound initial/resume/continue by the same admitted wall-clock limit.

        No upstream counterpart (checked: root ledger reserve/send checks,
        document impact call deadlines, Codex remaining_operation_timeout,
        Python asyncio.Timeout): a fresh invoke timeout is not a root deadline.
        Cancellation remains cooperative; it cannot prove external effects stop.
        """
        deadline, remaining = await self._calls.execution_deadline(owner, before_execution=before_execution)
        logger.info("framework_execution_deadline_selected", extra={"binding_id": owner.binding.binding_id,
            "deadline_at": deadline, "remaining_seconds": remaining, "source": "original_root_ledger"})
        timer = asyncio.timeout(max(0, remaining))
        try:
            if remaining > 0:
                async with timer:
                    if not before_execution:
                        # A resumed graph may write checkpoints before its
                        # next model call. Seed the same capture used after
                        # settlement, without inferring a fresh/empty budget.
                        await self._capture_checkpoint_budget(owner)
                    yield timer
                if not timer.expired():
                    return
        except TimeoutError:
            if not timer.expired():
                raise
        # Cancellation/late-response accounting has unwound before this read.
        # Do not invent zero usage or a completion proof for an interrupted graph.
        raise await self._execution_deadline_error(owner, source="timer")

    async def _execution_deadline_error(self, owner, *, source):
        from src.application.models.framework_model_budget_projection import read_model_budget_material

        material = await self.capture_root_budget(owner.binding)
        deadline = read_model_budget_material(owner.binding, material).policy.deadline_at
        logger.warning("framework_execution_deadline_exhausted", extra={"binding_id": owner.binding.binding_id,
            "deadline_at": deadline, "deadline_source": source, "external_effects_stopped": False})
        return FrameworkExecutionDeadlineExceeded(owner.binding.binding_id, material)

    async def capture_root_budget(self, binding) -> dict:
        """Read the existing root ledger without new reservations or settlement."""
        from src.application.models.framework_model_budget_projection import capture_model_budget_material

        snapshot = await self._calls.snapshot(binding)
        material = capture_model_budget_material(binding, snapshot)
        logger.info("framework_model_root_budget_captured", extra={"binding_id": binding.binding_id,
            "reserved_calls": snapshot.reserved_calls, "charged_tokens": snapshot.charged_tokens,
            "unknown_calls": snapshot.unknown_calls, "unmeasured_calls": snapshot.unmeasured_calls})
        return material

    async def require_native_task_reconciliation(self, owner) -> None:
        """Map a persisted native model failure to the model recovery contract.

        The graph reader detects the failed native task before LangGraph can
        re-enter a node. When the durable model ledger already records the
        corresponding attempt as ``unknown`` or ``invoking``, callers must see
        the model recovery exception so they cannot interpret the graph error
        as permission to resend. Other native task failures remain the generic
        graph reconciliation error owned by the graph boundary.
        """
        snapshot = await self._calls.snapshot(owner.binding)
        current = (owner.task_id, owner.attempt_id, owner.owner_epoch)

        def identities(call):
            return {
                (call.owner_task_id, call.owner_attempt_id, call.owner_epoch),
                *(
                    (transfer.successor.owner_task_id, transfer.successor.owner_attempt_id,
                     transfer.successor.owner_epoch)
                    for transfer in call.reservation_transfers
                ),
            }

        candidates = [call for call in snapshot.calls
            if call.phase in {"unknown", "invoking"} and current in identities(call)]
        if not candidates:
            return
        call = candidates[-1]
        logger.warning("framework_model_native_task_requires_reconciliation", extra={
            "binding_id": owner.binding.binding_id,
            "model_attempt_id": call.intent.attempt_id,
            "phase": call.phase,
            "recovery_reason": "native_task_requires_reconciliation",
        })
        raise FrameworkModelRecoveryRequired("native_task_requires_reconciliation", call)

    async def invoke(self, *, owner, model, model_key: str, execution_info, branch_name: str | None,
                     purpose: str, messages: list, tools: list, options: dict,
                     send: Callable[[], Awaitable[Any]], completed_response=None, ready_call=None,
                     summary_source_message_ids=None, summary_source_sha256=None) -> Any:
        """Reserve, commit intent, send once, then settle or retain uncertainty.

        No upstream counterpart (checked: LangChain model wrap hooks,
        ModelCallLimitMiddleware 1.4.6, PostgresDocumentImpactCalls): graph
        middleware does not own this application's root budget or lease.
        """
        if ready_call is not None and completed_response is not None:
            raise ValueError("A model call cannot select both an unsent reservation and a completed response")
        if ready_call is not None:
            if ready_call.intent.purpose == "summary":
                summary_source_message_ids = ready_call.intent.summary_source_message_ids
                summary_source_sha256 = ready_call.intent.summary_source_sha256
            try:
                await self._calls.execution_deadline(owner, before_execution=True)
                self._calls._require_unsent_reservation(ready_call)
                intent, envelope, model_visible_input_tokens = await self._require_graph_original(
                    owner=owner, expected=ready_call, model=model, model_key=model_key,
                    execution_info=execution_info, branch_name=branch_name, purpose=purpose,
                    messages=messages, tools=tools, options=options,
                    summary_source_message_ids=summary_source_message_ids,
                    summary_source_sha256=summary_source_sha256)
                current = (owner.task_id, owner.attempt_id, owner.owner_epoch)
                previous = (ready_call.owner_task_id, ready_call.owner_attempt_id, ready_call.owner_epoch)
                if current != previous:
                    await self._calls.transfer_ready(owner, expected=ready_call)
                else:
                    snapshot = await self._calls.snapshot(owner.binding)
                    if ready_call not in snapshot.calls:
                        raise FrameworkModelRecoveryRequired("reservation_predecessor_changed", ready_call)
            except Exception as exc:
                logger.warning("framework_model_ready_graph_rejected", extra={
                    "binding_id": owner.binding.binding_id, "model_attempt_id": ready_call.intent.attempt_id,
                    "error_type": type(exc).__name__})
                raise
            return await self._invoke_intent(owner=owner, intent=intent, send=send, usage_reader=model_usage,
                envelope=envelope, response_kind="langchain_messages", model_visible_input_tokens=model_visible_input_tokens)
        if completed_response is not None:
            if completed_response.intent.purpose == "summary":
                summary_source_message_ids = completed_response.intent.summary_source_message_ids
                summary_source_sha256 = completed_response.intent.summary_source_sha256
            result = await self.restore_completed_graph(owner=owner, expected=completed_response,
                model=model, model_key=model_key, execution_info=execution_info, branch_name=branch_name,
                purpose=purpose, messages=messages, tools=tools, options=options,
                summary_source_message_ids=summary_source_message_ids,
                summary_source_sha256=summary_source_sha256)
            await self._capture_checkpoint_budget(owner)
            await self._calls.verify_completed(owner, expected=completed_response)
            return result
        intent, envelope, model_visible_input_tokens = self._graph_intent(owner=owner,
            model=model, model_key=model_key, execution_info=execution_info, branch_name=branch_name,
            purpose=purpose, messages=messages, tools=tools, options=options,
            summary_source_message_ids=summary_source_message_ids,
            summary_source_sha256=summary_source_sha256)
        return await self._invoke_intent(owner=owner, intent=intent, send=send, usage_reader=model_usage,
            envelope=envelope, response_kind="langchain_messages", model_visible_input_tokens=model_visible_input_tokens)

    def _graph_intent(self, *, owner, model, model_key, execution_info, branch_name,
                      purpose, messages, tools, options, summary_source_message_ids=None,
                      summary_source_sha256=None):
        """Use one request/position contract for initial sends and original reads."""
        config = self._model_config_resolver(model_key)
        if config is None:
            raise ValueError("Governed model configuration is unavailable")
        fingerprint = model_config_fingerprint(config)
        built = (getattr(model, "metadata", None) or {}).get("qa_model_config_fingerprint")
        if fingerprint != built:
            logger.warning("framework_model_configuration_changed", extra={"binding_id": owner.binding.binding_id,
                "model_key": model_key})
            raise ValueError("Model configuration changed after the official model was resolved")
        if (execution_info is None or not execution_info.task_id
            or execution_info.thread_id != owner.binding.thread_id):
            raise ValueError("Governed model request requires its persisted graph task identity")
        envelope, model_visible_input_tokens = _graph_model_input(messages, tools, options, fingerprint)
        request_sha256 = hashlib.sha256(envelope).hexdigest()
        branch_id, parent_branch_id = graph_branch_lineage(
            branch_name=branch_name, checkpoint_namespace=execution_info.checkpoint_ns)
        logical = graph_model_logical_call_id(owner.binding, branch_id=branch_id,
            checkpoint_namespace=execution_info.checkpoint_ns, task_id=execution_info.task_id, purpose=purpose)
        output_tokens = max([config.max_output_tokens] + [value for name, value in options.items()
            if name in {"max_tokens", "max_completion_tokens", "max_output_tokens"}
            and isinstance(value, int) and not isinstance(value, bool)])
        intent = FrameworkModelCallIntent(position_version=1, attempt_id=uuid4().hex, logical_call_id=logical,
            branch_id=branch_id, parent_branch_id=parent_branch_id,
            checkpoint_namespace=execution_info.checkpoint_ns or None,
            purpose=purpose, model_key=model_key, model_config_fingerprint=fingerprint,
            transport=config.transport, request_sha256=request_sha256,
            # Keep the legacy estimate available; the ledger chooses the
            # frozen root's estimator before comparing or reserving intent.
            reserved_input_tokens=len(envelope) + 1024, reserved_output_tokens=output_tokens,
            summary_source_message_ids=summary_source_message_ids,
            summary_source_sha256=summary_source_sha256)
        return intent, envelope, model_visible_input_tokens

    async def restore_completed_graph(self, *, owner, expected, model, model_key: str,
                                      execution_info, branch_name: str | None, purpose: str,
                                      messages: list, tools: list, options: dict,
                                      summary_source_message_ids=None, summary_source_sha256=None):
        """Read a settled graph response without granting graph execution authority.

        No upstream counterpart (checked: restore_completed_dto, FrameworkModelEvidence,
        pinned LangChain ModelResponse): SDK checkpoints do not verify this
        application's selected response object or current physical owner.
        Returns a canonical ModelResponse: structured_response keeps the stored
        JSON form, without reconstructing an application-specific Python type.
        """
        try:
            return await self._restore_completed_graph(owner=owner, expected=expected, model=model,
                model_key=model_key, execution_info=execution_info, branch_name=branch_name,
                purpose=purpose, messages=messages, tools=tools, options=options,
                summary_source_message_ids=summary_source_message_ids,
                summary_source_sha256=summary_source_sha256)
        except Exception as exc:
            logger.warning("framework_model_completed_graph_rejected", extra={
                "binding_id": owner.binding.binding_id, "model_attempt_id": expected.intent.attempt_id,
                "error_type": type(exc).__name__})
            raise

    async def _restore_completed_graph(self, *, owner, expected, **arguments):
        expected = await self._calls.verify_completed(owner, expected=expected)
        await self._require_graph_original(owner=owner, expected=expected, **arguments)
        selected = next(item for item in expected.response_observations
            if item.observation_id == expected.settled_response_id)
        if selected.response_kind != "langchain_messages":
            raise ValueError("Completed response is not a graph model response")
        payload = await self._evidence.read_response(owner.binding, expected.intent, selected.response)
        result = decode_completed_graph_response(payload, expected.usage)
        await self._calls.verify_completed(owner, expected=expected)
        logger.info("framework_model_completed_graph_read", extra={
            "binding_id": owner.binding.binding_id, "model_attempt_id": expected.intent.attempt_id,
            "purpose": expected.intent.purpose, "settled_response_id": expected.settled_response_id})
        return result

    async def _require_graph_original(self, *, owner, expected, **arguments):
        """One frozen request rule for completed reads and explicit unsent sends."""
        if self._evidence is None:
            raise ValueError("Graph model selection requires its original evidence store")
        intent, envelope, model_visible_input_tokens = self._graph_intent(owner=owner, **arguments)
        budget = await self._calls.snapshot(owner.binding)
        if budget.policy.graph_input_reservation_version == 2:
            intent = intent.model_copy(update={"reserved_input_tokens": model_visible_input_tokens})
        if (intent.model_dump(exclude={"attempt_id"}) != expected.intent.model_dump(exclude={"attempt_id"})
            or intent.request_sha256 != expected.intent.request_sha256):
            raise ValueError("Completed graph import differs from its frozen request")
        if expected.request is None:
            if expected.phase != "ready":
                raise ValueError("Completed graph import has no original request asset")
        elif (expected.request.sha256 != intent.request_sha256
            or canonical_model_input(await self._evidence.read(expected.request)) != envelope):
            raise ValueError("Completed graph request asset differs from its frozen input")
        return intent, envelope, model_visible_input_tokens

    async def invoke_dto(self, *, owner, config: ModelConfigRecord, request: ModelInvocationRequest,
                         options: dict, send: Callable[[], Awaitable[Any]], purpose: str = "agent",
                         execution_deadline: asyncio.Timeout | None = None) -> Any:
        """Use the same lifecycle for application calls outside graph nodes."""
        scope = (self.execution_scope(owner, before_execution=True)
            if execution_deadline is None else nullcontext(execution_deadline))
        async with scope as deadline:
            intent, envelope = self._dto_intent(owner=owner, config=config, request=request, options=options,
                purpose=purpose)

            async def send_before_deadline():
                result = await send()
                # As with sync-durable graph return, a reliable DTO response
                # ends execution, not its evidence/late-accounting obligations.
                # This is only the DTO timer; never disarm a parent graph timer.
                if not deadline.expired():
                    deadline.reschedule(None)
                return result

            return await self._invoke_intent(owner=owner, intent=intent, send=send_before_deadline,
                usage_reader=lambda result: dto_model_usage(result, transport=config.transport),
                envelope=envelope, response_kind="model_invocation_result")

    def _dto_intent(self, *, owner, config, request, options, purpose: str = "agent"):
        current = self._model_config_resolver(config.key)
        fingerprint = model_config_fingerprint(config)
        if current is None or model_config_fingerprint(current) != fingerprint:
            raise ValueError("Model configuration changed before the DTO request was sent")
        envelope, logical = dto_call_contract(owner.binding, fingerprint, request, options)
        request_sha256 = hashlib.sha256(envelope).hexdigest()
        cleaned_purpose = str(purpose or "").strip()
        if not cleaned_purpose:
            raise ValueError("Governed DTO model invocation requires a purpose")
        intent = FrameworkModelCallIntent(position_version=1, attempt_id=uuid4().hex, logical_call_id=logical,
            branch_id="root", purpose=cleaned_purpose, model_key=config.key, model_config_fingerprint=fingerprint,
            transport=config.transport, request_sha256=request_sha256,
            reserved_input_tokens=len(envelope) + 1024, reserved_output_tokens=config.max_output_tokens)
        return intent, envelope

    async def restore_completed_dto(self, *, owner, expected, config: ModelConfigRecord,
                                    request: ModelInvocationRequest, options: dict,
                                    purpose: str = "agent") -> ModelInvocationResult:
        """Decode a specifically settled DTO response; never call the provider.

        This is an explicit application recovery port. It neither creates a
        successor nor writes a checkpoint, and cannot promote late observations.
        The caller's purpose must match the frozen intent, just as on initial send.
        """
        try:
            return await self._restore_completed_dto(owner=owner, expected=expected, config=config,
                request=request, options=options, purpose=purpose)
        except (Exception, asyncio.CancelledError) as exc:
            logger.warning("framework_model_completed_dto_rejected", extra={"binding_id": owner.binding.binding_id,
                "model_attempt_id": expected.intent.attempt_id, "purpose": expected.intent.purpose,
                "error_type": type(exc).__name__})
            raise

    async def _restore_completed_dto(self, *, owner, expected, config, request, options, purpose):
        if self._evidence is None:
            raise ValueError("Completed DTO import requires its original evidence store")
        expected = await self._calls.verify_completed(owner, expected=expected)
        intent, envelope = self._dto_intent(owner=owner, config=config, request=request, options=options,
            purpose=purpose)
        if (intent.model_dump(exclude={"attempt_id"}) != expected.intent.model_dump(exclude={"attempt_id"})
            or expected.request is None or expected.request.sha256 != intent.request_sha256):
            raise ValueError("Completed DTO import differs from its frozen request")
        original_request = await self._evidence.read(expected.request)
        if canonical_model_input(original_request) != envelope:
            raise ValueError("Completed DTO request asset differs from its frozen input")
        selected = next(item for item in expected.response_observations
            if item.observation_id == expected.settled_response_id)
        if selected.response_kind != "model_invocation_result":
            raise ValueError("Completed response is not an application DTO")
        payload = await self._evidence.read_response(owner.binding, expected.intent, selected.response)
        if (payload.get("kind") != "model_invocation_result"
            or payload.get("serializer") != {"name": "ModelInvocationResult", "version": "1"}):
            raise ValueError("Completed DTO response serializer is unsupported")
        result = ModelInvocationResult.model_validate(payload["data"])
        if result.model_dump(mode="json", exclude={"request_payload"}) != payload["data"]:
            raise ValueError("Completed DTO response contains unsupported data")
        if dto_model_usage(result, transport=config.transport) != expected.usage:
            raise ValueError("Completed DTO response usage differs from its settled ledger")
        # Object reads cross an external/async boundary. Verify the owner and
        # exact proof again before exposing a result to a recovery caller.
        await self._calls.verify_completed(owner, expected=expected)
        logger.info("framework_model_completed_dto_read", extra={"binding_id": owner.binding.binding_id,
            "model_attempt_id": expected.intent.attempt_id, "purpose": expected.intent.purpose,
            "settled_response_id": expected.settled_response_id})
        return result

    async def _persist_evidence(self, owner, intent, stage, operation):
        # Follow _settle_execution_tasks and the ledger mutation bridge, but
        # retain the whole upload -> existing reference write, not just the
        # thread. No provider send or authoritative settlement is shielded.
        pending = asyncio.create_task(operation, name=f"framework-model-evidence:{stage}")
        cancelled = None
        cancellation_count = 0
        context = {"binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
            "evidence_stage": stage}
        while not pending.done():
            try:
                await asyncio.shield(pending)
            except asyncio.CancelledError as exc:
                cancellation_count += 1
                if cancelled is None:
                    cancelled = exc
                    logger.warning("framework_model_evidence_cancellation_pending", extra=context)
            except Exception:
                if cancelled is None:
                    raise
                break
        if cancelled is not None:
            try:
                pending.result()
            except (Exception, asyncio.CancelledError) as exc:
                logger.error("framework_model_evidence_drained_after_cancel", extra={**context,
                    "outcome": "cancelled" if isinstance(exc, asyncio.CancelledError) else "failed",
                    "error_type": type(exc).__name__, "cancellation_count": cancellation_count})
            else:
                logger.warning("framework_model_evidence_drained_after_cancel", extra={**context,
                    "outcome": "returned", "cancellation_count": cancellation_count})
            raise cancelled
        return pending.result()

    async def _start_intent(self, *, owner, intent, envelope, model_visible_input_tokens=None):
        # Reserve and send permission use the database clock. A stale local
        # timer must not turn their root-deadline verdict into a model failure.
        try:
            saved = await self._calls.prepare_initial(owner, intent,
                model_visible_input_tokens=model_visible_input_tokens)
            intent = saved.intent
            if (saved.owner_epoch != owner.owner_epoch or saved.owner_task_id != owner.task_id
                or saved.owner_attempt_id != owner.attempt_id):
                raise FrameworkModelRecoveryRequired("position_owned_by_prior_attempt", saved)
            if self._evidence is not None and saved.request is None and saved.phase == "ready":
                async def save_request():
                    request = await self._evidence.store_request(owner, intent, envelope)
                    await self._calls.attach_request(owner, intent.attempt_id, request=request)

                await self._persist_evidence(owner, intent, "request", save_request())
            current, permitted = await self._calls.start(owner, intent.attempt_id)
        except FrameworkModelBudgetExceeded as exc:
            if exc.kind != "deadline":
                raise
            raise await self._execution_deadline_error(owner, source="ledger") from exc
        if not permitted:
            logger.warning("framework_model_reentry_requires_reconciliation", extra={
                "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id, "phase": current.phase})
            raise FrameworkModelRecoveryRequired("position_already_started", current)
        logger.info("framework_model_request_started", extra={"binding_id": owner.binding.binding_id,
            "model_attempt_id": intent.attempt_id, "logical_call_id": intent.logical_call_id,
            "branch_id": intent.branch_id, "purpose": intent.purpose, "transport": intent.transport})
        return intent

    async def _invoke_intent(self, *, owner, intent, send, usage_reader, envelope, response_kind,
            model_visible_input_tokens=None):
        intent = await self._start_intent(owner=owner, intent=intent, envelope=envelope,
            model_visible_input_tokens=model_visible_input_tokens)
        observation = None
        send_error = None
        try:
            active_observation = current_provider_call_observation()
            if active_observation is None:
                with observe_provider_call(intent.logical_call_id, intent.transport) as created_observation:
                    active_observation = created_observation
                    result = await send()
            else:
                result = await send()
        except (Exception, asyncio.CancelledError) as exc:
            result = completed_observed_model_response(active_observation, exc)
            if result is None:
                code = "request_cancelled" if isinstance(exc, asyncio.CancelledError) else "provider_request_failed"
                try:
                    await self._calls.mark_unknown(owner, intent.attempt_id, code=code)
                except Exception as accounting_error:
                    # Keep the original send failure visible. A failed settlement
                    # leaves invoking + its reservation for owner-bound reconciliation.
                    logger.error("framework_model_unknown_settlement_failed", extra={
                        "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
                        "error_type": type(accounting_error).__name__, "request_error_type": type(exc).__name__})
                    exc.add_note("Model attempt remains reserved and requires durable reconciliation")
                raise
            send_error = exc
            logger.warning("framework_model_handler_failed_after_response_observed", extra={
                "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
                "error_type": type(exc).__name__, "provider_attempt_count": active_observation.request_attempt_count})
        if self._evidence is not None:
            response = None

            async def save_response():
                nonlocal response
                response = await self._evidence.store_response(owner, intent, result, response_kind=response_kind)
                return await self._calls.append_response_observation(owner, intent.attempt_id,
                    response=response, response_kind=response_kind)

            async def save_wire():
                wire = await self._evidence.store_wire(owner, intent, active_observation)
                logger.info("framework_model_wire_candidate", extra={
                    "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
                    "has_observation": active_observation is not None,
                    "request_bytes": len(active_observation.request_body) if active_observation and active_observation.request_body is not None else 0,
                    "response_bytes": len(active_observation.response_body) if active_observation else 0,
                })
                if wire is not None:
                    await self._calls.append_wire_observation(owner, intent.attempt_id, observation=wire)

            try:
                observation = await self._persist_evidence(owner, intent, "response", save_response())
                await self._persist_evidence(owner, intent, "wire", save_wire())
            except (Exception, asyncio.CancelledError) as exc:
                # The response has arrived. Preserve uncertainty and any saved
                # object even if its ledger reference could not be confirmed.
                logger.error("framework_model_response_evidence_unconfirmed", extra={
                    "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
                    "response_sha256": response.sha256 if response is not None else None,
                    "response_uri": response.storage_uri if response is not None else None,
                    "error_type": type(exc).__name__})
                exc.add_note("Provider response arrived; reconcile evidence without resending the request")
                raise
        try:
            await self._calls.complete(owner, intent.attempt_id, usage=usage_reader(result),
                **({"response_id": observation.observation_id} if observation is not None else {}))
        except (Exception, asyncio.CancelledError) as exc:
            # An acknowledgement failure may occur before or after commit.
            # Preserve the durable phase; only reconciliation can decide which
            # outcome was saved. Never reissue the provider request here.
            logger.error("framework_model_response_settlement_failed", extra={
                "binding_id": owner.binding.binding_id, "model_attempt_id": intent.attempt_id,
                "error_type": type(exc).__name__})
            exc.add_note("Provider response arrived; verify the durable model attempt before continuation")
            raise
        await self._capture_checkpoint_budget(owner)
        if send_error is not None:
            raise send_error
        return result

    async def _capture_checkpoint_budget(self, owner) -> None:
        """Bind the settled root ledger to the next owner checkpoint."""
        from src.application.models.framework_model_budget_projection import capture_model_budget_material
        from src.runtime.execution_context import current_graph_event_sink

        sink = current_graph_event_sink()
        if sink is None or getattr(sink, "runtime_owner", None) != owner:
            return
        snapshot = await self._calls.snapshot(owner.binding)
        sink.bind_root_model_budget_material(capture_model_budget_material(owner.binding, snapshot))
        logger.debug("framework_checkpoint_root_budget_material_captured", extra={
            "binding_id": owner.binding.binding_id, "task_id": owner.task_id,
            "call_count": len(snapshot.calls)})
