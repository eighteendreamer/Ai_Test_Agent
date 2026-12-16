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
from src.schemas.framework_summary import summary_source_proof
from deepagents.middleware.summarization import (
    DEEPAGENTS_DEFAULT_SUMMARY_PROMPT, SummarizationMiddleware, compute_summarization_defaults,
)


logger = logging.getLogger(__name__)
_summary_state = ContextVar("framework_summary_state", default=None)


class _BoundSummarizationMiddleware(SummarizationMiddleware):
    # Keep the pinned SDK slot: a second summarizer would bypass the ledger.
    name = "SummarizationMiddleware"

    async def awrap_model_call(self, request, handler):
        # The SDK callback receives only trimmed messages. Keep the originating
        # native event local to this model invocation, including child branches.
        token = _summary_state.set(request.state)
        try:
            return await super().awrap_model_call(request, handler)
        finally:
            _summary_state.reset(token)


def governed_summarization(*, policy, owner, model, model_key, backend, branch_name=None,
                           completed_response=None):
    """Replace the official same-name slot using its custom summarizer API.

    LangChain 1.4.6 defaults to model.with_retry inside summarization. A custom
    callable receives the officially trimmed history and owns each actual
    request explicitly, avoiding that implicit retry loop.
    """
    selected_consumed = False

    async def summarize(messages):
        nonlocal selected_consumed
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
        if completed_response is not None and (not selected_consumed
            or graph_model_logical_call_id(owner.binding, branch_id="root",
                checkpoint_namespace=execution_info.checkpoint_ns, task_id=execution_info.task_id,
                purpose="summary") == completed_response.intent.logical_call_id):
            async def forbid_send():
                raise DeepAgentRuntimeError("A selected summary response cannot send a new model request.")

            result = await policy.invoke(completed_response=completed_response, model=model, **arguments,
                send=forbid_send)
            if (len(result.result) != 1 or not isinstance(result.result[0], AIMessage)
                or result.structured_response is not None):
                raise DeepAgentRuntimeError("Restored Deep Agents summary requires one AI message.")
            result = result.result[0]
        else:
            async with observe_framework_model(model,
                    logical_call_id=f"summary:{owner.task_id}:{execution_info.checkpoint_ns}",
                    transport=policy.model_transport(model_key)) as observed_model:
                result = await policy.invoke(model=observed_model, **arguments,
                    send=lambda: observed_model.ainvoke(request_messages,
                        config={"metadata": {"lc_source": "summarization", **internal_call_metadata()}}))
        summary = result.text.strip()
        if not summary:
            # The upstream custom-summarizer contract accepts empty strings.
            # Do not let one replace a real history range with an empty body.
            logger.warning("framework_summary_empty", extra={"binding_id": owner.binding.binding_id,
                "model_key": model_key, "branch_name": branch_name, "source_message_count": len(messages)})
            raise DeepAgentRuntimeError("Deep Agents summarization returned an empty summary.")
        if completed_response is not None:
            selected_consumed = True
        return summary

    defaults = compute_summarization_defaults(model)
    return _BoundSummarizationMiddleware(model=model, backend=backend, trigger=defaults["trigger"],
        keep=defaults["keep"], truncate_args_settings=defaults["truncate_args_settings"], summarizer=summarize)


def configure_model_policy(kwargs, *, policy, owner, model, model_key, completed_response=None, ready_call=None):
    """Explicitly wire every exposed model branch; do not assume inheritance."""
    backend = kwargs.get("backend") or StateBackend()
    summary_response = None
    if completed_response is not None and completed_response.intent.purpose == "summary":
        if ready_call is not None or completed_response.intent.branch_id != "root":
            raise DeepAgentRuntimeError("A restored summary requires an exclusive root model selection.")
        summary_response, completed_response = completed_response, None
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
        return [*existing, governed_summarization(policy=policy, owner=owner, model=branch_model,
            model_key=model_key, backend=backend, branch_name=branch_name,
            completed_response=summary_response if branch_name is None else None),
            FrameworkModelCallMiddleware(policy=policy, owner=owner, model_key=model_key, branch_name=branch_name,
                completed_response=(subagent_response if branch_name is not None else completed_response),
                ready_call=(subagent_ready_call if branch_name is not None else ready_call))]

    result = {**kwargs, "middleware": middleware(list(kwargs.get("middleware") or []))}
    if kwargs.get("subagents"):
        result["subagents"] = [{**agent, "middleware": middleware(list(agent.get("middleware") or []),
            branch_name=agent["name"], branch_model=agent.get("model", model))} for agent in kwargs["subagents"]]
    return result
