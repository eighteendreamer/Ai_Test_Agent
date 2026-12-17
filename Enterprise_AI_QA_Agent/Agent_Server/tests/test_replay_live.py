"""回放执行器真实浏览器验收（P2-1，RUN_LIVE_REPLAY=1 门控）。

真实 Chromium 回放一段录制：fill（css 定位）→ click（id 定位）→
click（仅像素定位，走几何重锚/坐标兜底）→ submit；断言逐步命中策略与
全通过；含一个脱敏 fill 被安全跳过。回放「真实点击」由页面脚本在
window 上留下痕迹（data-clicked），回放后读回验证动作真实生效。
"""

from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import pytest

from src.application.recorder.replay_executor import RecordingReplayExecutor, build_replay_plan
from src.schemas.recording import RecorderEvent

pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_LIVE_REPLAY") != "1",
    reason="set RUN_LIVE_REPLAY=1 to run live replay acceptance (needs chromium)",
)

_TEST_PAGE = "data:text/html;charset=utf-8," + quote(
    "<html><head><title>回放页</title></head><body>"
    "<form id='login' onsubmit='return false'>"
    "<input id='username' class='user-input' placeholder='用户名' />"
    "<input id='password' type='password' />"
    "<button id='submit' type='button' style='position:fixed;left:8px;top:250px;width:100px;height:40px'>登 录</button>"
    "<canvas id='board' width='200' height='100' style='position:fixed;left:8px;top:400px'></canvas>"
    "</form>"
    "<script>window.__marks = [];"
    "document.getElementById('username').addEventListener('input',"
    " () => window.__marks.push('fill:' + document.getElementById('username').value));"
    "document.getElementById('submit').addEventListener('click',"
    " () => window.__marks.push('click:submit'));"
    "document.getElementById('board').addEventListener('click',"
    " () => window.__marks.push('click:board'));"
    "</script></body></html>",
    safe="'=/< >:-.",
)


def _event(seq: int, etype: str, **overrides: Any) -> RecorderEvent:
    payload: dict[str, Any] = {
        "seq": seq,
        "type": etype,
        "page": {"url": _TEST_PAGE},
        "target": None,
        "value": None,
        "page_effect": {},
        "timestamp": datetime(2026, 8, 24, 12, 0, 0, tzinfo=timezone.utc),
    }
    payload.update(overrides)
    return RecorderEvent(**payload)


def test_live_replay_full_chain_with_strategy_hits() -> None:
    """fill(css) → 脱敏fill(skip) → click(id) → click(仅像素，几何重锚) 全链路。"""

    async def scenario() -> None:
        events = [
            # css 定位填用户名
            _event(
                0,
                "fill",
                target={"tag": "INPUT", "locators": {"css": "#username"}},
                value="alice",
            ),
            # 密码脱敏（长度）→ 安全跳过
            _event(
                1,
                "fill",
                target={"tag": "INPUT", "locators": {"css": "#password"},
                        "attributes": {"type": "password"}},
                value={"length": 8},
            ),
            # id 定位点登录
            _event(
                2,
                "click",
                target={"tag": "BUTTON", "locators": {"id": "submit", "text": "登 录"}},
            ),
            # 无 DOM locator 的 canvas 点击：pixel 三件套 → 几何重锚/坐标兜底
            _event(
                3,
                "click",
                target={"tag": "CANVAS"},
                pixel={
                    "viewport_point": {"x": 100, "y": 450},
                    "bbox": {"x": 8, "y": 400, "w": 200, "h": 100},
                    "rel_offset": {"rx": 0.5, "ry": 0.5},
                },
            ),
            # 旧定位均失效，但语义与空间锚点仍指向同一按钮 → geometry。
            _event(
                4,
                "click",
                target={"tag": "BUTTON", "role": "button", "locators": {
                    "id": "removed-submit", "css": "#removed-submit",
                    "xpath": "/html/body/button[99]", "text": "登 录",
                }},
                pixel={
                    "bbox": {"x": 8, "y": 250, "w": 100, "h": 40},
                    "rel_offset": {"rx": 0.5, "ry": 0.5},
                },
            ),
        ]
        executor = RecordingReplayExecutor(headless=True)
        report = await executor.execute(
            recording_id="rec-replay-1", entry_url=_TEST_PAGE, events=events
        )

        by_seq = {s.seq: s for s in report.steps}
        assert by_seq[0].status == "passed" and by_seq[0].strategy == "css"
        assert by_seq[1].status == "skipped" and by_seq[1].error == "sensitive_value_masked"
        assert by_seq[2].status == "passed" and by_seq[2].strategy == "id"
        # 像素策略命中（geometry 或 viewport_point 均为合法兜底）
        assert by_seq[3].status == "passed"
        assert by_seq[3].strategy in {"geometry", "viewport_point"}
        assert by_seq[4].status == "passed" and by_seq[4].strategy == "geometry"
        assert report.success_rate == 0.8

    asyncio.run(scenario())


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "expected"), [
    ("recover_fill", []),
    ("fill", []),
    ("click", ["click:board"]),
    ("dblclick", ["click:board", "click:board", "dblclick:board"]),
])
async def test_canvas_lookup_has_no_business_effect_before_dispatch(action, expected):
    from playwright.async_api import async_playwright

    event = _event(3, "fill" if action == "recover_fill" else action, value="sample",
                   target={"tag": "CANVAS"}, pixel={"viewport_point": {"x": 100, "y": 450}})
    step, = build_replay_plan([event])
    executor = RecordingReplayExecutor()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True)
        try:
            page = await browser.new_page()
            await page.goto(_TEST_PAGE)
            await page.evaluate("""() => document.getElementById('board').addEventListener(
                'dblclick', () => window.__marks.push('dblclick:board'))""")
            if action == "recover_fill":
                assert await executor._resume_decision(page, step, {"status": "in_progress"}) == "unknown"
            else:
                result = await executor._run_step(page, step)
                assert result.status == ("failed" if action == "fill" else "passed")
                if result.status == "passed":
                    assert result.strategy == "viewport_point"
            assert await page.evaluate("() => window.__marks") == expected
        finally:
            await browser.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(("action", "status", "value", "allowed"), [
    ("fill", "passed", "lost", False),
    ("fill", "verified", "lost", False),
    ("fill", "passed", "retained", True),
    ("fill", "verified", "retained", True),
    ("fill", "skipped", {"length": 5}, True),
    ("click", "passed", None, False),
])
async def test_fresh_context_must_prove_completed_prefix_before_next_action(action, status, value, allowed):
    url = "data:text/html," + quote('<input id="field" value="retained"><button id="send">Send</button>')
    events = [
        _event(0, action, target={"tag": "INPUT", "locators": {"css": "#field"}}, value=value),
        _event(2, "click", target={"tag": "BUTTON", "locators": {"css": "#send"}}),
    ]
    checkpoint = {"version": 1, "steps": {"0": {"seq": 0, "action": action, "status": status}},
                  "in_progress": None}
    writes = []

    async def save(state):
        writes.append(state)

    report = await RecordingReplayExecutor().execute_with_checkpoint(
        recording_id="new-context", entry_url=url, events=events, checkpoint=checkpoint, checkpoint_callback=save)
    if allowed:
        assert report.recovery_required is None
        assert report.steps[-1].status == "passed"
        assert writes[0]["in_progress"] == {"seq": 2, "action": "click"}
        assert len(writes) == 2
    else:
        assert writes == []
        assert report.recovery_required["reason"] == "recovery_context_unverified"
        assert report.recovery_required["seq"] == 2
        assert report.finished_at is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("other_field", [False, True])
async def test_only_the_last_write_to_the_same_field_can_supersede_a_fill(other_field):
    url = "data:text/html," + quote('<input id="former"><input id="current" value="final"><button id="send">Send</button>')
    first = "#former" if other_field else "#current"
    events = [
        _event(0, "fill", target={"tag": "INPUT", "locators": {"css": first}}, value="initial"),
        _event(1, "fill", target={"tag": "INPUT", "locators": {"css": "#current"}}, value="final"),
        _event(2, "click", target={"tag": "BUTTON", "locators": {"css": "#send"}}),
    ]
    receipts = {str(i): {"seq": i, "action": "fill", "status": "passed"} for i in (0, 1)}
    writes = []

    async def save(state):
        writes.append(state)

    report = await RecordingReplayExecutor().execute_with_checkpoint(
        recording_id="edited", entry_url=url, events=events,
        checkpoint={"version": 1, "steps": receipts, "in_progress": None}, checkpoint_callback=save)
    if other_field:
        assert not writes and report.recovery_required["reason"] == "recovery_context_unverified"
    else:
        assert report.recovery_required is None
        assert report.steps[-1].status == "passed" and len(writes) == 2
