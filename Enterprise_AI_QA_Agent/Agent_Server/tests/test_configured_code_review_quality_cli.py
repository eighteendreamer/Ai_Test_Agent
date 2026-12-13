"""Opt-in configured-model capture, reusing the original quality execution.

Selection and output limits are frozen before execution. This acceptance does
not authenticate a configured endpoint, impose a monetary cap, or adjudicate
model findings. Do not enable the live node before endpoint/fee authorization.
"""
from __future__ import annotations

import json
import os
from urllib.parse import urlsplit

import pytest
from pydantic import ValidationError

from src.application.models.framework_model_call_policy import model_config_fingerprint
from src.core.config import get_settings
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.schemas.model_config import ModelCapabilitiesOverride, ModelConfigRecord
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_code_review_quality_capture_cli as quality
from tests.test_framework_release_binding import current_source_release


REVIEW_CONTENT = (
    "Review /src/application/deep_agents/read_only_backend.py for correctness and resource use. "
    "Read the frozen source using the available read-only tools. Explain actionable findings "
    "with file and line evidence, and state limitations. Do not modify the source or infer a "
    "verdict from the case identifier. Return the structured cognitive result."
)


def prepare_configured_review_model(record, *, expected_sha256):
    """Map the existing MySQL record/DTO contract; never write shared config.

    Reference: MySQLModelConfigStore._row_to_record/upsert and the original
    quality CLI's isolated configuration table. OAuth refresh and headers not
    represented by that DTO are outside this finite API-key acceptance.
    """
    original = model_config_fingerprint(record)
    if original != expected_sha256:
        raise ValueError("Selected review configuration differs from its frozen fingerprint")
    if record.auth_type != "api_key" or not record.api_key:
        raise ValueError("Configured quality capture requires an existing API-key configuration")
    if record.extra_headers or record.temperature is not None:
        raise ValueError("Selected review configuration is not representable by the isolated MySQL DTO")
    if "task_execution" not in record.applications or not record.capabilities.tool_calling:
        raise ValueError("Selected review configuration must support task execution and tools")
    # Revalidate the capped record so incompatible reasoning budgets fail
    # before any API/Worker or credential-bearing provider request is started.
    try:
        capped = ModelConfigRecord.model_validate({**record.model_dump(),
            "max_output_tokens": min(record.max_output_tokens, 2048)})
    except ValidationError:
        # Pydantic's input repr can contain credential-bearing record fields.
        raise ValueError("Selected review configuration is incompatible with the output cap") from None
    payload = ModelConfigUpdateRequest(model_name=capped.name, provider=capped.provider,
        transport=capped.transport, request_profile=capped.request_profile.model_copy(deep=True)
            if capped.request_profile is not None else None,
        base_url=capped.api_base_url, api_key=capped.api_key, is_active=True,
        use_provider_defaults=False,
        capability_overrides=ModelCapabilitiesOverride(**capped.capabilities.model_dump()),
        auth_type=capped.auth_type, context_window=capped.context_window,
        max_output_tokens=capped.max_output_tokens, applications=["task_execution"])
    execution_sha = model_config_fingerprint(capped)
    declaration = {"scope": "operator_selected_configuration_not_provider_authentication",
        "model_key": capped.key, "model_id": capped.model_id, "transport": capped.transport,
        "endpoint_host": urlsplit(capped.api_base_url).hostname,
        "source_config_sha256": original, "execution_config_sha256": execution_sha,
        "max_output_tokens": capped.max_output_tokens, "max_calls_per_case": 4,
        "root_token_budget_per_case": 1_000_000, "deadline_seconds_per_case": 300,
        "monetary_cap_enforced": False}
    return payload, execution_sha, declaration


async def execute_configured_review_case(tmp_path, release, *, case_index, record,
    expected_sha256, capture_kind, max_calls_per_case=4):
    payload, execution_sha, declaration = prepare_configured_review_model(record,
        expected_sha256=expected_sha256)
    declaration["max_calls_per_case"] = max_calls_per_case
    (tmp_path / "configured-review-declaration.json").write_text(
        json.dumps(declaration, indent=2), encoding="utf-8")

    def validate_capture(capture, *, output_tokens_by_call, repeated_terminal_usage_by_call):
        assert capture["configuration"]["model_config_sha256"] == execution_sha
        measured = capture["measurements"]
        assert measured["model_calls"] is not None and 1 <= measured["model_calls"] <= max_calls_per_case
        assert measured["input_tokens"] is not None and measured["output_tokens"] is not None
        # The frozen limit applies to each physical call. Keep the provider's
        # reported usage intact even if duplicate stream counters are suspected.
        if (not isinstance(output_tokens_by_call, list)
            or len(output_tokens_by_call) != measured["model_calls"]
            or any(type(count) is not int or count < 0 for count in output_tokens_by_call)
            or sum(output_tokens_by_call) != measured["output_tokens"]):
            raise ValueError("Configured review per-call output differs from capture measurements")
        if (not isinstance(repeated_terminal_usage_by_call, list)
            or len(repeated_terminal_usage_by_call) != measured["model_calls"]
            or any(flag is not None and type(flag) is not bool for flag in repeated_terminal_usage_by_call)):
            raise ValueError("Configured review per-call usage flags differ from capture measurements")
        for index, count in enumerate(output_tokens_by_call, start=1):
            if count > declaration["max_output_tokens"]:
                raise ValueError(f"Configured review call {index} reported output exceeds "
                    f"the frozen limit ({count} > {declaration['max_output_tokens']})")
            if repeated_terminal_usage_by_call[index - 1]:
                raise ValueError(f"Configured review call {index} repeated terminal usage")

    return await quality.execute_frozen_review_case(tmp_path, release, case_index=case_index,
        model_payload=payload, capture_kind=capture_kind, provider_scope=declaration["scope"],
        review_content=REVIEW_CONTENT, validate_capture=validate_capture,
        max_calls_per_case=max_calls_per_case)


@pytest.mark.asyncio
@pytest.mark.parametrize("case_index", [0, 1])
@pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_CONFIGURED_CODE_REVIEW_QUALITY_TESTS", "RUN_LIVE_EXECUTION_CLI_TESTS")),
    reason="requires explicit configured-provider endpoint/fee authorization and existing local stores")
async def test_selected_configuration_produces_committed_review_capture(
    tmp_path, current_source_release, case_index,
):
    key = os.environ["QA_REVIEW_MODEL_KEY"]
    expected = os.environ["QA_REVIEW_MODEL_CONFIG_SHA256"]
    max_calls = int(os.getenv("QA_REVIEW_MAX_CALLS_PER_CASE", "4"))
    assert 1 <= max_calls <= 4
    # SELECT only. No shared initialize, activation, edits, or connection test.
    record = MySQLModelConfigStore(get_settings()).get_by_name(key)
    assert record.key == key
    await execute_configured_review_case(tmp_path, current_source_release, case_index=case_index,
        record=record, expected_sha256=expected, capture_kind="external_capture",
        max_calls_per_case=max_calls)
