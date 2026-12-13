"""Exercise configured capture with local answers; no shared model is read."""
import json
import os

import pytest

from src.application.models.framework_model_call_policy import model_config_fingerprint
from src.schemas.model_config import ModelCapabilities, ModelConfigRecord
from src.schemas.model_request_options import ModelRequestProfile
from tests import test_configured_code_review_quality_cli as configured
from tests import test_framework_chat_models as providers
from tests.model_stream_metrics_assertions import repeated_terminal_usage
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires original isolated stores, an empty assigned Redis DB, and local provider")


@pytest.mark.asyncio
@pytest.mark.parametrize("duplicate", [False, True])
async def test_configured_selection_reaches_original_cli_capture_with_capped_actual_wire(
    tmp_path, current_source_release, monkeypatch, duplicate,
):
    source = "src/application/deep_agents/read_only_backend.py"
    guidance = {"schema_version": 1, "scope": "cognitive_guidance_only",
        "summary": "A deliberately supplied loopback answer; no independent discovery verdict.",
        "evidence_refs": [source + ":1"], "limitations": ["Synthetic acceptance of the execution path only."]}
    original = providers._reply

    def reply(transport):
        response = original(transport)
        assert len(requests) in {1, 2}
        request = requests[-1]["body"]
        assert request["model"] == "selected-quality-loopback"
        assert request["max_completion_tokens"] == 2048 and "max_tokens" not in request
        assert request["stream"] is True
        if len(requests) == 1:
            calls = [{"id": "selected-source", "name": "read_file", "args": {"file_path": "/" + source}}]
            assert configured.REVIEW_CONTENT in json.dumps(request, ensure_ascii=False)
        else:
            tool, = [item for item in request["messages"] if item["role"] == "tool"]
            assert "sample.decode" in tool["content"]
            calls = [{"id": "selected-guidance", "name": "FrameworkCognitiveResult", "args": guidance}]
        response["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
            "tool_calls": [{"id": item["id"], "type": "function", "function": {"name": item["name"],
                "arguments": json.dumps(item["args"])}} for item in calls]})
        return response

    monkeypatch.setattr(providers, "_reply", reply)
    def events(values):
        if duplicate and len(requests) == 2:
            return repeated_terminal_usage(values, reason="tool_calls")
        return values

    with providers._provider("openai_chat_completions", stream_events=events) as (url, requests):
        record = ModelConfigRecord(key="selected-quality-loopback", name="selected-quality-loopback",
            model_id="selected-quality-loopback", provider="openai", transport="openai_chat_completions",
            api_base_url=url, api_key="SYNTHETIC_SELECTED_QUALITY_KEY", max_output_tokens=128000,
            context_window=1000000, capabilities=ModelCapabilities(streaming=True),
            request_profile=ModelRequestProfile(revision=3, chat_token_parameter="max_completion_tokens"))
        before = record.model_dump_json()
        execution = configured.execute_configured_review_case(tmp_path, current_source_release,
            case_index=0, record=record, expected_sha256=model_config_fingerprint(record),
            capture_kind="external_capture", max_calls_per_case=2)
        if duplicate:
            # §1078/1226: even the SDK aggregate of 338 fits below 2048.
            # A structurally valid result cannot make ambiguous usage exact.
            with pytest.raises(ValueError, match="call 2 repeated terminal usage"):
                await execution
            assert len(requests) == 2 and record.model_dump_json() == before
            path, = (tmp_path / "capture-0").glob("*/observation.json")
            observation = json.loads(path.read_bytes())
            assert observation["output_tokens_by_call"] == [3, 338]
            assert observation["repeated_terminal_usage_by_call"] == [False, True]
            assert not (tmp_path / "scored").exists()
            evidence = json.loads((tmp_path / "quality-cli-evidence.json").read_bytes())
            assert evidence["owned_objects_removed"] == evidence["retained_object_count"] == 8
            assert evidence["remaining_redis_keys"] == 0 and evidence["release_ready"] is False
            return
        capture = await execution
        for index in range(2):
            path, = (tmp_path / f"capture-{index}").glob("*/observation.json")
            assert json.loads(path.read_bytes())["repeated_terminal_usage_by_call"] == [False, False]
        declaration = json.loads((tmp_path / "configured-review-declaration.json").read_text(encoding="utf-8"))
        assert declaration["max_calls_per_case"] == 2
        assert record.model_dump_json() == before and len(requests) == 2
        assert capture["result"] == guidance and capture["configuration"]["capture_kind"] == "external_capture"
        assert capture["measurements"]["model_calls"] == 2
        assert capture["measurements"]["input_tokens"] == 14 and capture["measurements"]["output_tokens"] == 6
        report_path, = (tmp_path / "scored").glob("*/report.json")
        report = json.loads(report_path.read_bytes())
        assert report["status"] == "partial" and report["release_ready"] is False
        assert report["capture_authentication"] == "not_performed"
        selected, = [item for item in report["cases"] if item["case_id"] == "sample-boundary-before"]
        assert selected["status"] == "pending_adjudication"
