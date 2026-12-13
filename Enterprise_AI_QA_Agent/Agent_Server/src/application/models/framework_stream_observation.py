"""Observe one native graph model stream without modifying native messages."""
from langchain_core.callbacks import AsyncCallbackHandler
from langchain_core.messages import AIMessage

from src.application.model_clients.completion import model_completion_status
from src.application.model_clients.native_stream_facts import native_stream_facts


class FrameworkStreamObservationCallbacks(AsyncCallbackHandler):
    # Same inline official callback mechanism as the root text observer. The
    # captured per-call object keeps nested/concurrent calls out of this sample.
    raise_error = True
    run_inline = True

    def __init__(self, observation):
        self._observation = observation

    async def on_llm_new_token(self, token, *, chunk=None, **kwargs):
        if chunk is None:
            return  # Text without its official message chunk has no native provenance.
        self._observation.graph_stream_observed = True
        self._observation.stream_performance.text_delta(str(chunk.message.text))

    async def on_llm_end(self, response, *, run_id, **kwargs):
        generations = [generation for group in getattr(response, "generations", []) for generation in group]
        self._observation.model_responses.extend(
            message for generation in generations
            if isinstance((message := getattr(generation, "message", None)), AIMessage))


def graph_stream_performance(observation, intent, messages):
    """Observe the native usage/terminal boundary without normalizing missing counts.

    No upstream counterpart (checked: SDK application response envelope,
    DTO stream_performance_v1, pinned BaseChatModel callbacks): observations
    belong beside the response, not inside native message/checkpoint values.
    Other protocols use pinned SDK readers on the already captured wire bytes.
    """
    if observation is None or not observation.request_attempt_count or not observation.graph_stream_observed:
        return None
    # ToolStrategy also returns local ToolMessage receipts. As in model_usage,
    # only the provider's AIMessage carries the result of this physical stream.
    replies = [message for message in messages if isinstance(message, AIMessage)]
    if len(replies) != 1:
        return None
    if intent.transport != "openai_chat_completions":
        facts = native_stream_facts(observation, intent.transport)
        result = observation.stream_performance.snapshot(transport=intent.transport,
            usage=facts["usage"], terminal_received=facts["terminal_received"],
            completion_status=facts["completion_status"])
        result["limitations"] = list(dict.fromkeys(result["limitations"] + facts["limitations"]))
        result.update(native_response_sha256=facts["response_sha256"], output_usage_source="captured_native_stream")
        return result
    message, = replies
    metadata = message.response_metadata
    return observation.stream_performance.snapshot(transport=intent.transport,
        usage=message.usage_metadata, terminal_received=bool(metadata.get("finish_reason")),
        completion_status=model_completion_status(metadata), native_output_required=True)
