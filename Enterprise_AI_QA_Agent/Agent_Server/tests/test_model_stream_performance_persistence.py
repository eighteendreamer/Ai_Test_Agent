"""Timings are saved with the original DTO, never recalculated on restoration."""
import json
import os

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.runtime.execution_context import framework_owner_scope
from tests.test_agent_task_dispatch import harness
from tests.test_framework_chat_models import _config
from tests.test_framework_model_dto import dto_request
from tests.test_framework_model_policy import governed
from test_model_stream_performance_http import PATHS, timed_gateway
from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, stream_metric


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="requires actual RustFS alongside PG/Redis")
@pytest.mark.parametrize("path", PATHS)
async def test_original_stream_measurement_survives_pg_object_readback_without_resend(harness, tmp_path, path):
    transport = "openai_chat_completions" if path == "langchain_chat" else path
    labels = {"source": "dto", "transport": transport}
    tokens = stream_metric(TOKENS, **labels)
    count = stream_metric(OBSERVATIONS, **labels, outcome="measured")
    with timed_gateway(transport) as (url, sends):
        async with governed(harness, _config(transport, url)) as h:
            h.settings.model.langchain_model_adapter_enabled = path == "langchain_chat"
            for field in ("endpoint", "access_key", "secret_key"):
                value = os.getenv("QA_LIVE_RUSTFS_" + field.upper())
                if value is not None: setattr(h.settings.storage, "rustfs_" + field, value)
            objects = ArtifactStorageService(h.settings)
            h.policy._evidence = evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
            h.models.set_framework_model_call_policy(h.policy)
            request, deltas = dto_request(h), []
            async def receive(text): deltas.append(text)
            try:
                with framework_owner_scope(h.owner.runtime_owner):
                    async with h.models.stream_handler(receive):
                        options = h.models._framework_invocation_options(h.registry.current, h.models.governed_transport_options())
                        original = await h.models.invoke(h.request.model_key, request)
                measured = original.response_summary["stream_performance_v1"]
                before = await h.calls.snapshot(h.binding)
                call, = before.calls
                observed = next(value for value in call.response_observations if value.observation_id == call.settled_response_id)
                payload = await evidence.read_response(h.binding, call.intent, observed.response)
                assert payload["data"]["response_summary"]["stream_performance_v1"] == measured
                # Read through a fresh application evidence reader backed by actual RustFS.
                h.policy._evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
                prior_deltas = list(deltas)
                for _ in range(2):
                    restored = await h.policy.restore_completed_dto(owner=h.owner.runtime_owner, expected=call,
                        config=h.registry.current, request=request, options=options)
                    assert restored.response_summary["stream_performance_v1"] == measured
                assert len(sends) == 1 and deltas == prior_deltas and await h.calls.snapshot(h.binding) == before
                assert before.actual_tokens == 10 and measured["output_tokens"] == 3
                assert stream_metric(TOKENS, **labels) - tokens == 3
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured") - count == 1
                (tmp_path / "original-measurement.json").write_text(json.dumps(measured, indent=2), encoding="utf-8")
                (tmp_path / "object-response.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                for upload in await h.calls.evidence_uploads(h.binding):
                    await objects.delete_object_uri(upload.target.storage_uri)
                await objects.close()
