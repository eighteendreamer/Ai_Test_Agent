"""Retain the observed missing-structured-result failure before owned cleanup.

The local plain answer reproduces the proven None structured_response outcome;
it is not claimed to be the original configured provider's response bytes.
"""
import hashlib
import json
import os

import pytest

from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_code_review_quality_capture_cli as quality
from tests import test_framework_chat_models as providers
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires original isolated stores, an empty assigned Redis DB, and local provider")


@pytest.mark.asyncio
async def test_missing_structured_result_keeps_original_rows_and_wire_before_cleanup(
    tmp_path, current_source_release, monkeypatch,
):
    original = providers._reply

    def reply(transport):
        response = original(transport)
        assert len(requests) in {1, 2}
        if len(requests) == 1:
            response["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
                "tool_calls": [{"id": "failed-review-read", "type": "function", "function": {
                    "name": "read_file", "arguments": json.dumps({"file_path": "/" + quality.SOURCE})}}]})
        else:
            response["choices"][0].update(finish_reason="stop", message={"role": "assistant",
                "content": "Synthetic plain review; deliberately missing the structured tool result."})
        return response

    monkeypatch.setattr(providers, "_reply", reply)
    with providers._provider("openai_chat_completions") as (url, requests):
        with pytest.raises(AssertionError, match="interrupted"):
            await quality.execute_frozen_review_case(tmp_path, current_source_release, case_index=0,
                model_payload=ModelConfigUpdateRequest(model_name="failed-quality-local", provider="openai",
                    transport="openai_chat_completions", base_url=url, api_key="SYNTHETIC_FAILURE_KEY",
                    is_active=True, use_provider_defaults=False,
                    capability_overrides=ModelCapabilitiesOverride(streaming=False), max_output_tokens=2048),
                capture_kind="local_synthetic", provider_scope="local analogue of observed missing structured result")
        assert len(requests) == 2
        assert all(item["body"]["tool_choice"] == "required" for item in requests)
        folder = tmp_path / "quality-runtime-evidence"
        manifest = json.loads((folder / "manifest.json").read_bytes())
        assert manifest["scope"] == "read_only_test_observation"
        rows = json.loads((folder / "postgres-rows.json").read_bytes())
        assert any("checkpoints" in relation and records for relation, records in rows.items())
        assert len(manifest["objects"]) == 8
        for item in manifest["objects"]:
            raw = (folder / item["path"]).read_bytes()
            assert len(raw) == item["size_bytes"] and hashlib.sha256(raw).hexdigest() == item["sha256"]
        assert not list(tmp_path.glob("capture-*/*/captures.json"))
        evidence = json.loads((tmp_path / "quality-cli-evidence.json").read_bytes())
        assert evidence["owned_objects_removed"] == evidence["retained_object_count"] == 8
        assert evidence["release_ready"] is False
