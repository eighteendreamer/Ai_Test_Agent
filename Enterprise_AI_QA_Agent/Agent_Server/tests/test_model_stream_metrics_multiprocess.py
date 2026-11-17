"""Real SDK calls in two workers share counters, never per-request rate means."""
from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier, Event, Lock
from time import perf_counter, sleep

import pytest

from tests.model_stream_metrics_assertions import ACTIVE, TOKENS, OBSERVATIONS, RESPONSE, TTFT, stream_metric
from tests.test_case_planning import finish
from tests.test_framework_chat_models import TRANSPORTS
from tests.test_framework_chat_models import _provider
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
    entered, release = Event(), Event()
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
                entered.set()
                assert release.wait(10), "parent did not release the owned in-flight model calls"
            return finish()
        finally:
            with lock:
                active -= 1

    first, second, scraper = (Worker(tmp_path, code=MODEL_WORKER) for _ in range(3))
    labels = {"transport": transport, "source": "dto"}
    try:
        assert stream_metric(TOKENS, **labels, text=first.request()) == 0
        second.request()
        scraper.request()
        with provider(transport, False, content_supplier=content) as (url, sends, _):
            began = perf_counter()
            with ThreadPoolExecutor(max_workers=2) as pool:
                calls = [pool.submit(worker.request, url=url, transport=transport, count=count)
                    for worker, count in ((first, 2), (second, 3))]
                try:
                    assert entered.wait(10)
                    deadline = perf_counter() + 5
                    while True:
                        text = scraper.request()
                        live = stream_metric(ACTIVE, transport=transport, text=text)
                        if live == 5 or perf_counter() >= deadline:
                            break
                        sleep(.05)
                    (tmp_path / "inflight-metrics.txt").write_text(text, encoding="utf-8")
                    assert live == 5
                finally:
                    release.set()
                    for call in calls:
                        call.result()
            elapsed = perf_counter() - began
            assert peak == 5 and len(sends) == 5
            for worker in (first, second):
                text = worker.request()
                assert stream_metric(ACTIVE, transport=transport, text=text) == 0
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
        scraper.close()


def test_killed_sdk_worker_does_not_leave_an_active_gauge_or_fake_completed_output(tmp_path):
    entered, release = Event(), Event()

    def hold(handler, raw):
        entered.set()
        assert release.wait(10)
        try:
            handler.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass  # This exact owned SDK process was killed before response EOF.

    worker, scraper = Worker(tmp_path, code=MODEL_WORKER), Worker(tmp_path, code=MODEL_WORKER)
    try:
        worker.request()
        scraper.request()
        with _provider("openai_chat_completions", write_body=hold) as (url, sends):
            with ThreadPoolExecutor(max_workers=1) as pool:
                call = pool.submit(worker.request, url=url, transport="openai_chat_completions", count=1)
                try:
                    assert entered.wait(10)
                    deadline = perf_counter() + 5
                    while True:
                        text = scraper.request()
                        if stream_metric(ACTIVE, transport="openai_chat_completions", text=text) == 1:
                            break
                        assert perf_counter() < deadline
                        sleep(.05)
                    # The snapshot really contains an active sample before
                    # SIGKILL/TerminateProcess. The reader must check PID life.
                    (tmp_path / "before-kill-metrics.txt").write_text(text, encoding="utf-8")
                    worker.process.kill()
                    worker.process.wait(timeout=5)
                    with pytest.raises(AssertionError):
                        call.result(timeout=5)
                    text = scraper.request()
                    assert stream_metric(ACTIVE, transport="openai_chat_completions", text=text) == 0
                    assert stream_metric(TOKENS, source="dto", transport="openai_chat_completions", text=text) == 0
                    assert len(sends) == 1
                    (tmp_path / "after-kill-metrics.txt").write_text(text, encoding="utf-8")
                finally:
                    release.set()
    finally:
        if worker.process.poll() is None:
            worker.process.kill()
            worker.process.wait(timeout=5)
        worker.close()
        scraper.close()
