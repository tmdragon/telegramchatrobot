"""项目总览「检查进度记忆」：点行内「打开 VPS」当书签（纯前端、只存本机浏览器）。

口径（用户 2026-12-13 拍板）：
- 只存在本机浏览器（localStorage，按浏览器隔离）：不改数据库、不写后端接口、不发请求。
- 标记只表示「本次打开过」，不是项目状态：不联动任何状态字段。
- 「下一个」= 当前列表（筛选后可见）顺序里，下一条还没打开过、且能打开的行。
- 现有行为一个都不能变：打开 VPS 仍开新标签页 + 复制密码 + 写审计；无链接仍禁用。
"""
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "web" / "static" / "js"
MEM_JS = JS_DIR / "overview-check-memory.js"


def _project(pid: str) -> Project:
    now = datetime.now(timezone.utc)
    fields = [
        Field(name="项目编号", value=pid, column_index=1, row_index=2, recognized_as="project_id"),
        Field(name="项目名称", value=f"{pid} 项目", column_index=2, row_index=2, recognized_as="project_name"),
        Field(name="状态", value=StatusCode.WAITING_SUBMIT.value, column_index=3, row_index=2,
              recognized_as="status"),
    ]
    return Project(
        project_id=pid,
        project_name=f"{pid} 项目",
        package_name=f"com.example.{pid.lower()}",
        status=StatusCode.WAITING_SUBMIT,
        status_changed_at=now,
        sheets=[SheetView(spreadsheet_id="ss", sheet_name="项目主表", fields=fields, fetched_at=now)],
    )


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "overview.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None)
    cache = ProjectCache()
    cache.replace([_project("TT-9008"), _project("TT-9009")])
    app.state.cache = cache
    return TestClient(app)


def _js() -> str:
    return MEM_JS.read_text(encoding="utf-8")


def _code() -> str:
    """去掉注释行，只留代码 —— 负向断言（「没有 preventDefault」）不能被注释里的字眼骗过。"""
    return "\n".join(
        line for line in _js().splitlines() if not line.strip().startswith("//")
    )


# ---------- 页面入口 ----------

def test_page_ships_hidden_check_memory_bar(client):
    text = client.get("/").text
    assert 'id="check-memory-bar"' in text
    # 平时不显示：有记录时才由 JS 打开。
    assert 'class="check-memory-bar" hidden' in text
    # 必须放在卡片外面：卡片有 overflow:hidden，吸顶在里面会失效。
    assert text.index('id="check-memory-bar"') < text.index('class="overview-card"')


def test_bar_sticks_below_the_status_bar_not_over_it():
    """独立打开时顶部状态栏自己吸顶（z-index 更高），提示条要排在它下面，不能盖住手动/自动刷新。"""
    code = _code()
    assert 'document.querySelector(".status-bar")' in code
    assert "getComputedStyle(sb).position" in code
    assert "bar.style.top" in code
    css = (ROOT / "src" / "web" / "static" / "css" / "app.css").read_text(encoding="utf-8")
    assert "position: sticky" in css and ".check-memory-bar" in css


def test_page_row_open_vps_button_untouched(client):
    """现有按钮一个都不能变：仍按机器渲染、没机器/没链接仍禁用。"""
    text = client.get("/").text
    assert 'data-vps-open="' in text or "打开 VPS" in text
    assert 'title="这个项目还没有分配机器"' in text


def test_open_vps_behavior_untouched_in_template():
    page = (ROOT / "src" / "web" / "templates" / "overview.html").read_text(encoding="utf-8")
    assert "clip.openAndCopyPassword(" in page
    assert 'source: "overview"' in page
    assert 'window.open(url, "_blank", "noopener,noreferrer")' in page


def test_module_mounted_only_on_overview_page():
    bootstrap = (JS_DIR / "page-bootstrap.js").read_text(encoding="utf-8")
    assert 'import("./overview-check-memory.js")' in bootstrap
    assert "mem.init()" in bootstrap


def test_module_and_css_are_served(client):
    assert client.get("/static/js/overview-check-memory.js").status_code == 200
    css = client.get("/static/css/app.css").text
    for cls in ("check-memory-bar", "overview-row--viewed", "overview-row--last-visited"):
        assert cls in css


# ---------- 只存本机、不动后端 ----------

def test_module_is_local_only():
    code = _code()
    assert 'localStorage.getItem(STORE_KEY)' in code and "localStorage.setItem(STORE_KEY" in code
    # 不发任何请求、不写后端接口。
    assert "fetch(" not in code
    assert "/api/" not in code
    assert '"POST"' not in code and "XMLHttpRequest" not in code


def test_module_never_touches_project_status():
    code = _code()
    assert "dataset.status" not in code
    assert "status-badge" not in code
    # 只加/去掉自己那几个 class。
    for cls in ("overview-row--viewed", "overview-row--last-visited"):
        assert cls in code


def test_module_does_not_intercept_existing_click():
    code = _code()
    assert "preventDefault" not in code
    assert "stopPropagation" not in code
    assert "window.open(" not in code      # 开链接仍由原来的处理函数负责


# ---------- 记书签 / 已查看 ----------

def test_marks_only_when_row_open_vps_actually_clicked():
    js = _js()
    assert 'table.addEventListener("click"' in js
    assert 'ev.target.closest("[data-vps-open]")' in js
    assert "if (!btn || btn.disabled) return;" in js  # 禁用的按钮点了不算
    assert "state.viewed[pid]" in js and 'state.last = { project_id: pid' in js


def test_viewed_mark_is_a_row_class_plus_small_tag():
    js = _js()
    assert "✓ 已查看" in js
    assert "overview-row__viewed-mark" in js


def test_bar_shows_last_checked_with_relative_time():
    js = _js()
    assert "上次检查到：" in js
    assert "分钟前" in js and "小时前" in js and "天前" in js


# ---------- 「下一个」怎么判定 ----------

def test_next_row_is_next_unviewed_openable_row_in_current_visible_order():
    js = _js()
    assert 'document.querySelectorAll("#overview-table tbody .overview-row")' in js
    # 只在筛选后可见的行里找，按当前列表顺序往后，绕一圈。
    assert "tr.style.display !== \"none\"" in js
    assert "_canOpen(tr)" in js
    assert "!state.viewed[tr.dataset.projectId]" in js
    assert "(idx + i + n) % n" in js
    # 不回到锚点自己（跳到的那一行没打开就再按一次，应该往后走）。
    assert "if (idx >= 0 && tr === rows[idx]) continue;" in js


def test_next_jumps_and_can_open_vps_from_there():
    js = _js()
    assert 'button("下一个 ▸"' in js
    assert "scrollIntoView" in js
    # 从提示条直接打开：点的是那一行自己的按钮，走原来那套（开链接 + 复制 + 审计）。
    assert 'button("打开 VPS"' in js
    assert "if (btn && !btn.disabled) btn.click();" in js


def test_next_says_done_when_nothing_left():
    js = _js()
    assert "这一轮都看过了。" in js
    assert "当前筛选下没有能打开的行。" in js


# ---------- 滚动 / 清除 ----------

def test_scroll_to_last_row_only_on_page_load():
    js = _js()
    # 切回页签只补标记，不滚动（页签之间要保留滚动位置）。
    assert 'document.addEventListener("cgr:tab-active", () => _applyMarks(state));' in js
    assert "setTimeout(tryScroll, 60)" in js


def test_bar_hidden_without_records_and_clear_needs_two_clicks():
    js = _js()
    assert "bar.hidden = true" in js
    assert "清除标记" in js and "确认清除？" in js
    assert "clearArmed" in js
    assert "state.viewed = {}" in js
