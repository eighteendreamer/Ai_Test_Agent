"""Replay the retained real response offline; no configured endpoint is called.

The production projector already rejected this response correctly. These are
regressions for that rejection and truthful usage, not a new successful review
or a repair of the configured endpoint's behavior.
"""
import json
from pathlib import Path

import pytest
from langchain_core.messages import messages_from_dict

from src.application.deep_agents.result_projection import DeepAgentRuntimeError
from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest
from src.application.models.framework_model_call_policy import model_usage
from tests.test_framework_native_terminal import Model


FIXTURE = Path(__file__).parent / "fixtures/configured_review_missing_structured_v1.json"


def observed_response():
    fixture = json.loads(FIXTURE.read_bytes())
    message, = messages_from_dict([fixture["native_message"]])
    return fixture, message


@pytest.mark.asyncio
async def test_observed_length_response_never_becomes_cognitive_result_or_retries(monkeypatch):
    fixture, message = observed_response()
    assert fixture["request_contract"]["tool_choice"] == "required"
    assert fixture["request_contract"]["structured_tool"]["function"]["name"] == "FrameworkCognitiveResult"
    assert message.response_metadata["finish_reason"] == "length" and not message.tool_calls
    assert '"schema_version":1' in message.content and "<|tool_call_begin|>" in message.content
    model = Model(responses=[message])
    generate = model._generate
    calls = []

    def observed(*args, **kwargs):
        calls.append(True)
        return generate(*args, **kwargs)

    monkeypatch.setattr(model, "_generate", observed)

    async def resolve(key):
        return model

    with pytest.raises(DeepAgentRuntimeError, match="no valid cognitive structured result"):
        await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
            session_id="offline-response-replay", turn_id="offline-response-turn", trace_id="offline-replay",
            model_key="offline-fixture", system_prompt="Return the selected structured cognitive result.",
            messages=[{"role": "user", "content": "Replay a retained native response without any provider call."}],
            structured_output_version=1))
    assert len(calls) == 1


def test_reported_output_usage_is_retained_without_clamping_to_requested_cap():
    fixture, message = observed_response()
    usage = model_usage(message)
    assert fixture["request_contract"]["max_completion_tokens"] == 2048
    assert message.usage_metadata["output_token_details"]["reasoning"] == 3003
    assert usage.input_tokens == 13952 and usage.output_tokens == 5051 and usage.total_tokens == 19003
    assert usage.output_tokens > fixture["request_contract"]["max_completion_tokens"]
    # The observation did not prove complete HTTP-body consumption. Preserve
    # that limit instead of promoting it into full wire/provider authority.
    assert fixture["provenance"]["response_complete"] is False
    assert fixture["provenance"]["model_claims_adjudicated"] is False
