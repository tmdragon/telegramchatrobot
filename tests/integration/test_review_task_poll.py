"""提审工作台任务区域的轮询（任务进度 / 最近任务 / 任务明细）。

口径（用户 2026-12-13）：
- 10 秒一次，和机器面板一致；只重画这三块，不整页重载。
- 数据没变不重画；有确认弹框开着不重画；区域里有按钮正被禁用（点击在飞）不重画。
- 新画出来的按钮要重新绑事件（派 cgr:review-refreshed，沿用删除任务那套局部刷新）。
- 页签切走 / 页面隐藏 / 顶部「自动刷新」关掉 → 停表；恢复 → 立刻查一次再继续。
- 只读：只 GET 本页 HTML，不改任务执行逻辑、不碰后端状态机。
"""
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.store.db import Store
from src.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "web" / "static" / "js"
POLL_JS = JS_DIR / "review-task-poll.js"


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())
    return SimpleNamespace(app=app, http=TestClient(app, headers={"X-Review-API-Key": "test-key"}))


def _js() -> str:
    return POLL_JS.read_text(encoding="utf-8")


# ---------- 轮询口径 ----------

def test_poll_interval_matches_machine_panel():
    js = _js()
    assert "POLL_MS = 10_000" in js
    assert "setInterval(load, POLL_MS)" in js


def test_poll_only_replaces_task_areas_without_full_reload():
    js = _js()
    for area in ("review-progress", "review-recent", "review-details"):
        assert area in js
    assert "DOMParser" in js and "replaceWith" in js
    # 不整页重载：滚动位置、其它页签里填了一半的表单都不能丢。
    assert "location.reload()" not in js
    assert "window.location.reload()" not in js


def test_poll_is_read_only():
    """只读：只 GET 本页 HTML，不发任何写请求，不改任务执行逻辑。"""
    js = _js()
    assert "fetch(window.location.href" in js
    assert '"POST"' not in js and "method:" not in js
    assert "/api/" not in js


def test_poll_skips_redraw_when_nothing_changed():
    js = _js()
    assert "_signature(fresh) === _signature(now)" in js
    # 运行期属性（重试按钮绑过事件后留下的 data-retry-bound）要在比较前抹掉，
    # 否则每 10 秒都会误判「变了」而白白重画。
    assert "data-retry-bound" in js
    assert "cloneNode(true)" in js


def test_poll_skips_redraw_while_modal_open_or_click_in_flight():
    js = _js()
    assert "_modalOpen()" in js and 'querySelectorAll(".modal")' in js
    assert "_busy(ids)" in js and 'button[disabled]' in js


def test_poll_rebinds_new_buttons_via_existing_partial_refresh_event():
    js = _js()
    assert "cgr:review-refreshed" in js
    page = (ROOT / "src" / "web" / "templates" / "review_workflow.html").read_text(encoding="utf-8")
    assert "cgr:review-refreshed" in page  # 页面脚本确实监听这个事件重新绑「重试」


def test_poll_stops_when_tab_hidden_or_auto_refresh_off():
    js = _js()
    assert "document.hidden" in js and "tabActive" in js and "_isAutoOn()" in js
    assert "cgr.autoRefresh" in js
    # 三个停/启信号都监听，恢复时立刻查一次再重新计时。
    for signal in ("cgr:tab-active", "visibilitychange", "cgr:shell-auto-refresh", "storage"):
        assert signal in js
    assert js.count("restart()") >= 5
    assert "clearInterval(timer)" in js


def test_poll_is_mounted_only_on_review_page():
    bootstrap = (JS_DIR / "page-bootstrap.js").read_text(encoding="utf-8")
    assert 'import("./review-task-poll.js")' in bootstrap
    assert "poll.init()" in bootstrap


def test_poll_script_is_served(env):
    response = env.http.get("/static/js/review-task-poll.js")
    assert response.status_code == 200
    assert "export function init" in response.text
