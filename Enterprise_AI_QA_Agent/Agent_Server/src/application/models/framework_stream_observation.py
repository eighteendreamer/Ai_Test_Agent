"""Observe one native graph model stream without modifying native messages."""
from langchain_core.callbacks import AsyncCallbackHandler

from src.application.model_clients.completion import model_completion_status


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


def graph_stream_performance(observation, intent, messages):
    """Only the verified Chat DTO/native boundary is enabled in this substep.

    No upstream counterpart (checked: SDK application response envelope,
    DTO stream_performance_v1, pinned BaseChatModel callbacks): observations
    belong beside the response, not inside native message/checkpoint values.
    Other graph protocols need their own native usage/terminal boundary first.
    """
    if (observation is None or not observation.request_attempt_count or not observation.graph_stream_observed
            or intent.transport != "openai_chat_completions" or len(messages) != 1):
        return None
    message = messages[0]
    metadata = message.response_metadata
    return observation.stream_performance.snapshot(transport=intent.transport,
        usage=message.usage_metadata, terminal_received=bool(metadata.get("finish_reason")),
        completion_status=model_completion_status(metadata), native_output_required=True)
