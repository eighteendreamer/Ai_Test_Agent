"""Shipped ReportsView/API with real SDK original and PG/RustFS history.

Only ReportsView is hosted, not the full App/main; provider responses stay
loopback controlled. No route response, report or persistence port is faked.
"""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
from uuid import uuid4

from fastapi import FastAPI
import httpx
from playwright.async_api import async_playwright, expect
import pytest
import uvicorn

from src.api.api_auth_middleware import APIAuthenticationMiddleware
from src.api.routes.reports import router
from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.report_service import ReportService
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)


@asynccontextmanager
async def report_browser(app, tmp_path, credential):
    # Counterpart: document_plugin_browser's owned localhost host and Vite
    # proxy. Retain the actual ReportsView and existing auth proxy unchanged.
    web=Path(__file__).resolve().parents[2]/'agent_web'
    node=shutil.which('node')
    assert node and (web/'node_modules/vite/bin/vite.js').is_file()
    listener=socket.socket(); listener.bind(('127.0.0.1',0))
    api_origin=f'http://127.0.0.1:{listener.getsockname()[1]}'
    server=uvicorn.Server(uvicorn.Config(app,log_level='warning',timeout_graceful_shutdown=5))
    serving=asyncio.create_task(server.serve(sockets=[listener]))
    with socket.socket() as reservation:
        reservation.bind(('127.0.0.1',0)); port=reservation.getsockname()[1]
    host=web/('__report_probe_'+uuid4().hex+'.html')
    assert not host.exists()
    host.write_text('''<html><head><meta charset="utf-8"></head><body><div id="app"></div>
<script type="module">
import {createApp} from 'vue';
import ReportsView from '/src/views/ReportsView.vue';
import {registerLocale,setLocale} from '/src/services/i18n.ts';
import zhCN from '/src/locales/zh-CN.ts';
import '/src/styles.css';
registerLocale('zh-CN',zhCN);setLocale('zh-CN');createApp(ReportsView).mount('#app');
</script></body></html>''',encoding='utf-8')
    vite=None; errors=[]; network=[]
    try:
        with (tmp_path/'history-vite.stdout').open('wb') as out,(tmp_path/'history-vite.stderr').open('wb') as err:
            vite=subprocess.Popen([node,str(web/'node_modules/vite/bin/vite.js'),'--host','127.0.0.1',
                '--port',str(port),'--strictPort'],cwd=web,
                env={**os.environ,'VITE_API_PROXY_TARGET':api_origin,'API_AUTH_TOKEN':credential},
                stdin=subprocess.DEVNULL,stdout=out,stderr=err)
            url=f'http://127.0.0.1:{port}/{host.name}'
            async with httpx.AsyncClient() as client:
                async with asyncio.timeout(30):
                    while True:
                        assert vite.poll() is None, 'Owned Vite exited; see preserved stdout/stderr'
                        try:
                            if server.started and (await client.get(url)).status_code==200: break
                        except httpx.ConnectError: pass
                        await asyncio.sleep(.1)
                assert (await client.get(api_origin+'/api/v1/reports')).status_code==401
            async with async_playwright() as playwright:
                browser=await playwright.chromium.launch()
                try:
                    page=await browser.new_page(viewport={'width':1440,'height':1100})
                    page.on('pageerror',lambda error:errors.append(str(error)))
                    page.on('response',lambda response:network.append({'path':response.url.split('?')[0].split('/')[-1],
                        'status':response.status,'method':response.request.method})
                        if '/api/v1/reports' in response.url else None)
                    await page.goto(url)
                    yield page,errors,network
                finally:
                    try:
                        await page.screenshot(path=str(tmp_path/'history-browser.png'),full_page=True)
                        (tmp_path/'history-browser-aria.txt').write_text(await page.locator('body').aria_snapshot(),encoding='utf-8')
                    finally: await browser.close()
    finally:
        if vite is not None:
            if vite.poll() is None: vite.terminate()
            try: await asyncio.to_thread(vite.wait,timeout=10)
            except subprocess.TimeoutExpired:
                vite.kill(); await asyncio.to_thread(vite.wait,timeout=10)
        server.should_exit=True
        try: await asyncio.wait_for(serving,timeout=10)
        finally:
            listener.close()
            assert host.parent==web and host.name.startswith('__report_probe_')
            host.unlink(missing_ok=True)


@live
@pytest.mark.skipif(os.getenv('RUN_LIVE_REPORT_HISTORY_BROWSER')!='1',reason='explicit real Chromium/loopback reports host')
@pytest.mark.asyncio
async def test_browser_recovers_uncertain_index_of_original_sdk_report_without_another_load(formal_harness,tmp_path):
    async def check(p):
        settings=p.h.settings.model_copy(deep=True)
        settings.database.postgres_perf_runs_table='ai_browser_index_'+uuid4().hex
        metrics=PerfMetricsStore(settings); objects=p.h.policy._evidence._objects
        original=deepcopy(p.job)
        app=FastAPI(); app.include_router(router,prefix='/api/v1')
        credential=uuid4().hex
        app.add_middleware(APIAuthenticationMiddleware,api_token=credential,api_v1_prefix='/api/v1',app_env='test')
        def reader(enabled=True):
            return ReportService(store=p.h.store,tool_job_service=p.h.jobs,
                perf_metrics_store=PerfMetricsStore(settings) if enabled else None,
                artifact_storage_service=objects if enabled else None)
        captured=[]
        try:
            assert await metrics.initialize()
            app.state.report_service=reader()
            before=await app.state.report_service.list_reports_page(limit=100)
            async with report_browser(app,tmp_path,credential) as (page,errors,network):
                await expect(page.get_by_role('heading',name='报告中心',exact=True)).to_be_visible()
                await page.locator('.batch-item').filter(has_text=original.session_id[:8]).click()
                button=page.get_by_role('button',name='保存到性能历史',exact=True)
                await expect(button).to_be_visible()
                grade=await page.locator('.grade-box').inner_text()
                assert not [r for r in network if r['method']=='POST']
                assert await metrics.list_ai_stream_reports(project_id=p.formal.project.id)==[]
                async def lost(route):
                    response=await route.fetch(); assert response.status==200
                    captured.append(await response.json()); await route.abort('failed')
                await page.route('**/ai-stream-history',lost)
                await button.click()
                await expect(page.get_by_role('alert')).to_contain_text('保存尚未确认，可以重试')
                assert len(captured)==1 and captured[0]['status']=='saved'
                assert len(await metrics.list_ai_stream_reports(project_id=p.formal.project.id))==1
                app.state.report_service=reader()
                await page.unroute('**/ai-stream-history')
                await page.get_by_role('button',name='重试保存',exact=True).click()
                await expect(page.get_by_role('status')).to_contain_text('本次已确认保存到性能历史')
                assert await page.locator('.grade-box').inner_text()==grade
                assert await app.state.report_service.list_reports_page(limit=100)==before
                assert await p.h.jobs.get_job(original.id)==original
                assert await p.s.calls.snapshot(p.s.binding)==p.ledger and len(p.sends)==5
                history=await metrics.list_ai_stream_reports(project_id=p.formal.project.id)
                assert len(history)==1 and history[0]['run_id']==original.id
                assert history[0]['metrics']==original.output_payload['metrics']
                app.state.report_service=reader(False)
                await page.get_by_role('button',name='刷新',exact=True).click()
                await expect(page.locator('.history-index-panel')).to_have_count(0)
                assert not errors,errors
                (tmp_path/'history-browser.json').write_text(json.dumps({'scope':'shipped ReportsView, actual auth proxy/routes; no full App/main',
                    'lost_saved_receipt':captured[0],'history_rows':len(history),'original_job':original.id,
                    'original_metrics_persistence':original.output_payload['metrics_persistence'],
                    'grade_before_after':grade,'provider_calls':len(p.sends),'page_errors':errors,
                    'reports_network':network,'disabled_action_hidden':True},ensure_ascii=False,indent=2),encoding='utf-8')
        finally:
            with postgres_connect(settings) as conn,conn.cursor() as cur:
                cur.execute(f'DROP TABLE IF EXISTS {metrics._table}')
    await run_formal(formal_harness,tmp_path,'openai_chat_completions','approved',after_approved=check)
