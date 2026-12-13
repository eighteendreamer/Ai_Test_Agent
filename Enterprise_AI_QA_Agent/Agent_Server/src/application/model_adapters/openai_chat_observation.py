"""Observe native Chat usage before the pinned LangChain mapper fills defaults."""
from langchain_openai import ChatOpenAI

from src.application.model_clients.http_observation import current_provider_call_observation


class UsageObservedChatOpenAI(ChatOpenAI):
    """Keep the official conversion and add only an out-of-band observation.

    No upstream counterpart (checked: ChatOpenAI 1.6.2
    _convert_chunk_to_generation_chunk/_create_usage_metadata and the existing
    UsagePreservingChatAnthropic boundary): missing native completion_tokens
    becomes normalized zero. Performance cannot treat that default as measured.
    """

    def _convert_chunk_to_generation_chunk(self, chunk, default_chunk_class, base_generation_info):
        converted = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        observation = current_provider_call_observation()
        usage = chunk.get("usage")
        if observation is not None and isinstance(usage, dict) and usage:
            observation.stream_performance.native_output_usage(usage, choices=chunk.get("choices"))
        return converted
