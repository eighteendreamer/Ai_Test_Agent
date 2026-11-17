"""Real SDK calls in two workers share counters, never per-request rate means."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Lock
from time import perf_counter

import pytest

from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, RESPONSE, TTFT, stream_metric
from tests.test_case_planning import finish
from tests.test_framework_chat_models import TRANSPORTS
from tests.test_metrics_multiprocess import Worker
from tests.test_model_completion_http import provider


MODEL_WORKER = r'''
import asyncio, json, sys
import httpx
from fastapi import FastAPI
from src.api.routes.metrics import router
from src.application.models.model_runtime_service import ModelRuntimeService
from src.core.config import get_settings
from src.schemas.model_config import ModelConfigRecord, ModelInvocationRequest
app = FastAPI()
app.include_router(router)
async def command(payload):
    if payload.get('url'):
        transport = payload['transport']
        config = ModelConfigRecord(key='fixture', name='fixture',
            provider='google' if transport.startswith('google') else 'anthropic' if transport.startswith('anthropic') else 'openai',
            transport=transport, model_id='fixture-model', api_base_url=payload['url'],
            api_key='local-fixture-marker', max_output_tokens=512)
        class Registry:
            def get_runtime_config(self, key):
                assert key == config.key
                return config
        settings = get_settings().model_copy(deep=True)
        settings.model.langchain_model_adapter_enabled = False
        runtime = ModelRuntimeService(Registry(), settings)
        async def invoke():
            async def receive(_): pass
            async with runtime.stream_handler(receive):
                result = await runtime.invoke('fixture', ModelInvocationRequest(system_prompt='Return the local fixture.',
                    messages=[{'role':'user','content':'owned concurrent stream'}]))
            return result.response_summary['stream_performance_v1']
        measurements = await asyncio.gather(*(invoke() for _ in range(payload['count'])))
        assert all(row['output_tokens'] == 3 and row['request_attempt_count'] == 1 for row in measurements)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/metrics')
        return {'status': response.status_code, 'body': response.text}
for line in sys.stdin:
    payload = json.loads(line)
    if payload.get('exit'): break
    print(json.dumps(asyncio.run(command(payload))), flush=True)
'''


@pytest.mark.parametrize("transport", TRANSPORTS)
def test_two_sdk_workers_share_completed_tokens_and_preserve_retired_totals(tmp_path, transport):
    gate, lock = Barrier(5, timeout=10), Lock()
    active, peak = 0, 0
    gated = True

    def content():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if gated:
                gate.wait()
            return finish()
        finally:
            with lock:
                active -= 1

    first, second = Worker(tmp_path, code=MODEL_WORKER), Worker(tmp_path, code=MODEL_WORKER)
    labels = {"transport": transport, "source": "dto"}
    try:
        assert stream_metric(TOKENS, **labels, text=first.request()) == 0
        second.request()
        with provider(transport, False, content_supplier=content) as (url, sends, _):
            began = perf_counter()
            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(worker.request, url=url, transport=transport, count=count)
                    for worker, count in ((first, 2), (second, 3))]
                for call in calls:
                    call.result()
            elapsed = perf_counter() - began
            assert peak == 5 and len(sends) == 5
            for worker in (first, second):
                text = worker.request()
                assert stream_metric(TOKENS, **labels, text=text) == 15
                assert stream_metric(OBSERVATIONS, **labels, outcome="measured", text=text) == 5
                for histogram in (TTFT, RESPONSE):
                    assert stream_metric(histogram + "_count", **labels, text=text) == 5
            first.close()
            assert stream_metric(TOKENS, **labels, text=second.request()) == 15
            gated = False
            text = second.request(url=url, transport=transport, count=1)
            assert stream_metric(TOKENS, **labels, text=text) == 18 and len(sends) == 6
            # Scrapes/readbacks must neither send providers nor add counters.
            assert stream_metric(TOKENS, **labels, text=second.request()) == 18 and len(sends) == 6
            (tmp_path / "shared-metrics.txt").write_text(text, encoding="utf-8")
            (tmp_path / "throughput.json").write_text(json.dumps({"transport": transport,
                "physical_streams": 5, "completed_output_tokens": 15, "provider_peak": peak,
                "observation_seconds": elapsed, "completed_output_tokens_per_second": 15 / elapsed,
                "clock_scope": "one parent perf_counter window around both workers",
                "scope": "controlled loopback SDKs and shared metrics; not supplier capacity or durable billing"}, indent=2), encoding="utf-8")
    finally:
        first.close()
        second.close()
