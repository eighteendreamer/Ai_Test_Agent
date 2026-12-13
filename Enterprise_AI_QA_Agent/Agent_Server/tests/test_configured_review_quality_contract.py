"""Configured quality execution freezes selection, without authenticating a provider."""
import importlib
import json

import pytest

from src.application.models.framework_model_call_policy import model_config_fingerprint
from src.schemas.model_config import ModelConfigRecord
from src.schemas.model_request_options import ModelReasoningOptions, ModelRequestProfile


def configured():
    return importlib.import_module("tests.test_configured_code_review_quality_cli")


def source_model(**changes):
    values = dict(key="selected-review", name="selected-review", model_id="selected-review",
        provider="openai", transport="openai_chat_completions", api_base_url="https://provider.invalid/v1",
        api_key="SYNTHETIC_QUALITY_CREDENTIAL", max_output_tokens=128000,
        context_window=1000000, request_profile=ModelRequestProfile(revision=3,
            chat_token_parameter="max_completion_tokens"))
    values.update(changes)
    return ModelConfigRecord(**values)


@pytest.mark.parametrize("limit", [1000, 128000])
def test_selection_copies_explicit_configuration_and_caps_output_without_mutating_source(limit):
    record = source_model(max_output_tokens=limit)
    before = record.model_dump_json()
    payload, expected, declaration = configured().prepare_configured_review_model(
        record, expected_sha256=model_config_fingerprint(record))
    assert record.model_dump_json() == before
    assert payload.model_name == record.model_id and payload.transport == record.transport
    assert payload.base_url == record.api_base_url and payload.api_key == record.api_key
    assert payload.request_profile == record.request_profile and payload.request_profile is not record.request_profile
    assert payload.context_window == record.context_window and payload.is_active
    assert payload.max_output_tokens == min(limit, 2048)
    assert payload.capability_overrides.model_dump() == record.capabilities.model_dump()
    clone = ModelConfigRecord.model_validate({**record.model_dump(), "max_output_tokens": min(limit, 2048)})
    assert expected == model_config_fingerprint(clone)
    assert declaration["source_config_sha256"] == model_config_fingerprint(record)
    assert declaration["execution_config_sha256"] == expected
    assert declaration["monetary_cap_enforced"] is False
    assert record.api_key not in json.dumps(declaration)
    assert record.api_base_url not in json.dumps(declaration)


@pytest.mark.asyncio
async def test_configured_execution_rejects_changed_configuration_before_shared_execution(tmp_path, monkeypatch):
    module = configured()
    async def forbidden(*args, **kwargs):
        pytest.fail("changed selection reached execution")
    monkeypatch.setattr(module.quality, "execute_frozen_review_case", forbidden)
    with pytest.raises(ValueError, match="configuration differs"):
        await module.execute_configured_review_case(tmp_path, (), case_index=0,
            record=source_model(), expected_sha256="0" * 64, capture_kind="external_capture")


@pytest.mark.asyncio
async def test_configured_execution_calls_original_quality_chain_without_catalogue_answers(tmp_path, monkeypatch):
    module = configured()
    record = source_model()
    calls = []
    async def shared(directory, release, **kwargs):
        calls.append(kwargs)
        assert directory == tmp_path and release == () and kwargs["case_index"] == 0
        assert kwargs["capture_kind"] == "external_capture"
        assert kwargs["review_content"] == module.REVIEW_CONTENT
        assert not any(word in kwargs["review_content"] for word in ("65536", "read_bytes", "decode", "two catalogued"))
        _, expected, _ = module.prepare_configured_review_model(record,
            expected_sha256=model_config_fingerprint(record))
        capture = {"configuration": {"model_config_sha256": expected},
            "measurements": {"model_calls": 2, "input_tokens": 14, "output_tokens": 6}}
        kwargs["validate_capture"](capture, output_tokens_by_call=[3, 3], repeated_terminal_usage_by_call=[False, False])
        for flags in (None, [False], [0, 1], ["false", None]):
            with pytest.raises(ValueError, match="per-call usage flags differ"):
                kwargs["validate_capture"](capture, output_tokens_by_call=[3, 3], repeated_terminal_usage_by_call=flags)
        with pytest.raises(ValueError, match="call 1 repeated terminal usage"):
            kwargs["validate_capture"](capture, output_tokens_by_call=[3, 3], repeated_terminal_usage_by_call=[True, False])
        for invalid in (None, [6], [True, 5], [None, 6], [-1, 7], [3, 4]):
            with pytest.raises(ValueError, match="per-call output differs"):
                kwargs["validate_capture"](capture, output_tokens_by_call=invalid, repeated_terminal_usage_by_call=[None, None])
        kwargs["validate_capture"]({**capture,
            "measurements": {**capture["measurements"], "output_tokens": 2048}},
            output_tokens_by_call=[0, 2048], repeated_terminal_usage_by_call=[None, None])
        return capture
    monkeypatch.setattr(module.quality, "execute_frozen_review_case", shared)
    capture = await module.execute_configured_review_case(tmp_path, (), case_index=0,
        record=record, expected_sha256=model_config_fingerprint(record), capture_kind="external_capture")
    assert len(calls) == 1 and capture["measurements"]["model_calls"] == 2


def test_credential_refresh_is_outside_fixed_model_call_acceptance():
    record = source_model(auth_type="oauth2", oauth_refresh_token="SYNTHETIC_REFRESH")
    with pytest.raises(ValueError, match="API-key"):
        configured().prepare_configured_review_model(record, expected_sha256=model_config_fingerprint(record))


@pytest.mark.asyncio
async def test_configured_execution_propagates_explicit_remaining_call_cap(tmp_path, monkeypatch):
    module = configured()
    record = source_model()
    calls = []

    async def shared(directory, release, **kwargs):
        calls.append(kwargs)
        assert kwargs["max_calls_per_case"] == 2
        declaration = json.loads((directory / "configured-review-declaration.json").read_text(encoding="utf-8"))
        assert declaration["max_calls_per_case"] == kwargs["max_calls_per_case"]
        capped = ModelConfigRecord.model_validate({**record.model_dump(), "max_output_tokens": 2048})
        capture = {"configuration": {"model_config_sha256": model_config_fingerprint(capped)},
            "measurements": {"model_calls": 2, "input_tokens": 14, "output_tokens": 6}}
        kwargs["validate_capture"](capture, output_tokens_by_call=[3, 3], repeated_terminal_usage_by_call=[False, False])
        return capture

    monkeypatch.setattr(module.quality, "execute_frozen_review_case", shared)
    await module.execute_configured_review_case(tmp_path, (), case_index=0, record=record,
        expected_sha256=model_config_fingerprint(record), capture_kind="external_capture", max_calls_per_case=2)
    assert len(calls) == 1


def test_incompatible_capped_reasoning_reports_no_credential_values():
    record = source_model(provider="anthropic", transport="anthropic_messages",
        request_profile=ModelRequestProfile(reasoning_style="budget",
            default_reasoning=ModelReasoningOptions(budget_tokens=4096)))
    with pytest.raises(ValueError, match="incompatible with the output cap") as rejected:
        configured().prepare_configured_review_model(record, expected_sha256=model_config_fingerprint(record))
    assert record.api_key not in str(rejected.value)


@pytest.mark.asyncio
@pytest.mark.parametrize("outputs", [
    # §1078: SDK counters from the four 64-token diagnostics, including
    # duplicated cumulative streaming usage. Never infer a corrected charge.
    [237], [338], [148], [334],
    [65, 1],  # Below the aggregate ceiling, above it on the first attempt.
])
async def test_configured_capture_rejects_each_reported_output_over_limit(tmp_path, monkeypatch, outputs):
    module = configured()
    record = source_model(max_output_tokens=64)
    expected = model_config_fingerprint(record)

    async def shared(directory, release, **kwargs):
        capture = {"configuration": {"model_config_sha256": expected},
            "measurements": {"model_calls": len(outputs), "input_tokens": 14, "output_tokens": sum(outputs)}}
        kwargs["validate_capture"](capture, output_tokens_by_call=outputs, repeated_terminal_usage_by_call=[None] * len(outputs))
        return capture

    monkeypatch.setattr(module.quality, "execute_frozen_review_case", shared)
    with pytest.raises(ValueError, match="reported output exceeds"):
        await module.execute_configured_review_case(tmp_path, (), case_index=0, record=record,
            expected_sha256=expected, capture_kind="external_capture")
