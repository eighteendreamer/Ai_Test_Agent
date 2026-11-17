"""Production main exposes original CLI stream totals after terminal replay."""
import json

import pytest

from src.runtime.framework_release_archive import restore_release
from tests.model_stream_metrics_assertions import ACTIVE, TOKENS, OBSERVATIONS, RESPONSE, stream_metric
from tests.test_framework_release_binding import current_source_release
from tests.test_ai_stream_production_cli import pytestmark
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)
from tests.test_metrics_core import parse_samples


@pytest.mark.asyncio
async def test_original_main_and_sdk_clis_share_metrics_without_recounting_terminal_replay(tmp_path, current_source_release, monkeypatch):
    store, reference = current_source_release
    source = tmp_path / "r"
    restore_release(store, reference, source)
    directory = tmp_path / "shared-metrics"
    directory.mkdir()
    monkeypatch.setenv("QA_METRICS_MULTIPROCESS_DIR", str(directory.resolve()))
    observed = {}

    async def metrics(client, phase, sends, phases):
        response = await client.get(f"http://127.0.0.1:{client.base_url.port}/metrics")
        assert response.status_code == 200
        text = response.text
        assert stream_metric(ACTIVE, transport="openai_chat_completions", text=text) == 0
        (tmp_path / (phase + "-model-metrics.txt")).write_text(text, encoding="utf-8")
        # §512's first real sample exposed two incorrect test assumptions:
        # planning also streams, while this formal graph uses plain ainvoke
        # (application/json), without an event-stream consumer. Prove the
        # actual wire selection instead of fabricating native stream metrics.
        assert len(sends) == len(phases) == 6
        assert phases.count("planning") == 1 and phases.count("sdk_load") == 3
        assert phases.count("graph_tool") == phases.count("graph_receipt") == 1
        streamed = [kind for request, kind in zip(sends, phases) if request["body"].get("stream") is True]
        assert sorted(streamed) == ["planning", "sdk_load", "sdk_load", "sdk_load"]
        for caller, count in (("dto", len(streamed)), ("native_graph", 0)):
            labels = {"source": caller, "transport": "openai_chat_completions"}
            actual_tokens = stream_metric(TOKENS, **labels, text=text)
            assert actual_tokens == count * 3
            actual_observations = stream_metric(OBSERVATIONS, **labels, outcome="measured", text=text)
            assert actual_observations == count
            assert stream_metric(OBSERVATIONS, **labels, outcome="unconfirmed", text=text) == 0
            assert stream_metric(RESPONSE + "_count", **labels, text=text) == count
        observed[phase] = sorted((name, sorted(labels.items()), value)
            for name, labels, value in parse_samples(text) if name.startswith("qa_model_stream_"))

    await run_main(tmp_path, (store, source, reference), "approved", "openai_chat_completions", metrics_probe=metrics)
    assert observed["completed"] == observed["replayed"]
    (tmp_path / "model-metrics-replay.json").write_text(json.dumps(observed, indent=2), encoding="utf-8")
