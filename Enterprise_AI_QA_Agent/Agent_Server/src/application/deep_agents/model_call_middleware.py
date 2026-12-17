"""Explicit policy wiring for main, named subagent and summary model calls."""
from __future__ import annotations

from contextvars import ContextVar
import logging

from langchain.agents.middleware.internal_call_transformer import internal_call_metadata
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.messages.utils import get_buffer_string
from langgraph.runtime import get_runtime
from deepagents.backends import StateBackend
from src.application.deep_agents.result_projection import DeepAgentRuntimeError
# Keep the existing import path for installed readers and callers.
from src.application.models.framework_model_middleware import FrameworkModelCallMiddleware
from src.application.models.framework_model_call_policy import graph_model_logical_call_id
from src.application.models.framework_model_observation import observe_framework_model
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.schemas.framework_summary import summary_source_proof
from deepagents.middleware.summarization import (
    DEEPAGENTS_DEFAULT_SUMMARY_PROMPT, SummarizationMiddleware, compute_summarization_defaults,
)


logger = logging.getLogger(__name__)
_summary_state = ContextVar("framework_summary_state", default=None)


class _BoundSummarizationMiddleware(SummarizationMiddleware):
    # Keep the pinned SDK slot: a second summarizer would bypass the ledger.
    name = "SummarizationMiddleware"

    def __init__(self, *, selected_summary, graph_call, **kwargs):
        super().__init__(**kwargs)
        self.pending_summary = selected_summary
        self._graph_call = graph_call

    def _partition_messages(self, conversation_messages, cutoff_index):
        # Deep Agents 0.7.13 partitions only after a positive cutoff, before
        # offloading media/history and invoking the summarizer concurrently.
        if self._graph_call is not None:
            selected = self._graph_call.selection_for(get_runtime().execution_info)
            if selected is not None:
                logger.warning("framework_summary_before_selected_model_rejected", extra={
                    "model_attempt_id": selected.intent.attempt_id, "model_purpose": selected.intent.purpose})
                raise FrameworkMessageStageRecoveryRequired(
                    "Unexpected summary before the selected root model or subagent request.")
        return super()._partition_messages(conversation_messages, cutoff_index)

    async def awrap_model_call(self, request, handler):
        async def after_summary(updated_request):
            if self.pending_summary is not None:
                logger.warning("framework_selected_summary_not_consumed", extra={
                    "model_attempt_id": self.pending_summary.intent.attempt_id,
                    "model_purpose": self.pending_summary.intent.purpose})
                raise FrameworkMessageStageRecoveryRequired(
                    "The selected summary must be consumed before the main model call.")
            return await handler(updated_request)

        # The SDK callback receives only trimmed messages. Keep the originating
        # native event local to this model invocation, including child branches.
        token = _summary_state.set(request.state)
        try:
            return await super().awrap_model_call(request, after_summary)
        finally:
            _summary_state.reset(token)


def governed_summarization(*, policy, owner, model, model_key, backend, branch_name=None,
                           completed_response=None, ready_call=None, graph_call=None):
    """Replace the official same-name slot using its custom summarizer API.

    LangChain 1.4.6 defaults to model.with_retry inside summarization. A custom
    callable receives the officially trimmed history and owns each actual
    request explicitly, avoiding that implicit retry loop.
    """
    selected = ready_call if ready_call is not None else completed_response

    async def summarize(messages):
        prompt = DEEPAGENTS_DEFAULT_SUMMARY_PROMPT.format(messages=get_buffer_string(messages, format="xml"))
        request_messages = [HumanMessage(content=prompt)]
        try:
            source_ids, source_sha256, source_version = summary_source_proof(messages, _summary_state.get() or {})
        except ValueError as exc:
            logger.warning("framework_summary_source_rejected", extra={
                "binding_id": owner.binding.binding_id, "source_message_count": len(messages)})
            raise DeepAgentRuntimeError("Summary source messages require stable identities.") from exc
        execution_info = get_runtime().execution_info
        arguments = dict(owner=owner, model_key=model_key, execution_info=execution_info,
            branch_name=branch_name, purpose="summary", messages=request_messages, tools=[], options={},
            summary_source_message_ids=source_ids, summary_source_sha256=source_sha256,
            summary_source_version=source_version)
        original_position = selected is not None and (middleware.pending_summary is not None
            or graph_model_logical_call_id(owner.binding, branch_id="root",
                checkpoint_namespace=execution_info.checkpoint_ns, task_id=execution_info.task_id,
                purpose="summary") == selected.intent.logical_call_id)
        if original_position and completed_response is not None:
            async def forbid_send():
                raise DeepAgentRuntimeError("A selected summary response cannot send a new model request.")

            result = await policy.invoke(completed_response=completed_response, model=model, **arguments,
                send=forbid_send)
            if (len(result.result) != 1 or not isinstance(result.result[0], AIMessage)
                or result.structured_response is not None):
                raise DeepAgentRuntimeError("Restored Deep Agents summary requires one AI message.")
            result = result.result[0]
        else:
            if original_position and middleware.pending_summary is None:
                raise DeepAgentRuntimeError("A consumed summary reservation cannot send twice.")
            async with observe_framework_model(model,
                    logical_call_id=f"summary:{owner.task_id}:{execution_info.checkpoint_ns}",
                    transport=policy.model_transport(model_key)) as observed_model:
                result = await policy.invoke(model=observed_model, ready_call=middleware.pending_summary, **arguments,
                    send=lambda: observed_model.ainvoke(request_messages,
                        config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}}))
        summary = result.text.strip()
        if not summary:
            # The upstream custom-summarizer contract accepts empty strings.
            # Do not let one replace a real history range with an empty body.
            logger.warning("framework_summary_empty", extra={"binding_id": owner.binding.binding_id,
                "model_key": model_key, "branch_name": branch_name, "source_message_count": len(messages)})
            raise DeepAgentRuntimeError("Deep Agents summarization returned an empty summary.")
        middleware.pending_summary = None
        return summary

    defaults = compute_summarization_defaults(model)
    middleware = _BoundSummarizationMiddleware(model=model, backend=backend, trigger=defaults["trigger"],
        keep=defaults["keep"], truncate_args_settings=defaults["truncate_args_settings"], summarizer=summarize,
        selected_summary=selected, graph_call=graph_call)
    return middleware


def configure_model_policy(kwargs, *, policy, owner, model, model_key, completed_response=None, ready_call=None):
    """Explicitly wire every exposed model branch; do not assume inheritance."""
    backend = kwargs.get("backend") or StateBackend()
    if ready_call is not None and completed_response is not None:
        raise DeepAgentRuntimeError("A restored model requires an exclusive selection.")
    selected = ready_call if ready_call is not None else completed_response
    summary_response = summary_ready = None
    if selected is not None and selected.intent.purpose == "summary":
        if selected.intent.branch_id != "root":
            raise DeepAgentRuntimeError("A restored summary requires an exclusive root model selection.")
        summary_response, summary_ready = completed_response, ready_call
        completed_response = ready_call = None
    subagent_response = None
    subagent_ready_call = None
    if completed_response is not None and completed_response.intent.purpose == "subagent":
        subagent_response, completed_response = completed_response, None
    elif completed_response is not None and completed_response.intent.purpose != "agent":
        raise DeepAgentRuntimeError("A restored graph response has an unsupported model purpose.")
    if ready_call is not None and ready_call.intent.purpose == "subagent":
        subagent_ready_call, ready_call = ready_call, None
    elif ready_call is not None and ready_call.intent.purpose != "agent":
        raise DeepAgentRuntimeError("A restored graph reservation has an unsupported model purpose.")

    def middleware(existing, branch_name=None, branch_model=model):
        graph_call = FrameworkModelCallMiddleware(policy=policy, owner=owner, model_key=model_key,
            branch_name=branch_name,
            completed_response=(subagent_response if branch_name is not None else completed_response),
            ready_call=(subagent_ready_call if branch_name is not None else ready_call))
        summary = governed_summarization(policy=policy, owner=owner, model=branch_model,
            model_key=model_key, backend=backend, branch_name=branch_name, graph_call=graph_call,
            completed_response=summary_response if branch_name is None else None,
            ready_call=summary_ready if branch_name is None else None)
        return [*existing, summary, graph_call]

    result = {**kwargs, "middleware": middleware(list(kwargs.get("middleware") or []))}
    if kwargs.get("subagents"):
        result["subagents"] = [{**agent, "middleware": middleware(list(agent.get("middleware") or []),
            branch_name=agent["name"], branch_model=agent.get("model", model))} for agent in kwargs["subagents"]]
    return result
