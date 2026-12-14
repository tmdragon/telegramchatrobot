"""项目总览「返回顶部」+「回到上次定位」（纯前端，只动本机浏览器）。

口径（用户 2026-12-14 提需求，本轮实现）：
- 「返回顶部」：悬浮按钮，滚过约一屏才出现，只滚自己那份文档（嵌在页签 iframe 里也只动当前页签）。
- 「回到上次定位」：复用已有的检查进度记忆（localStorage cgr.checkMemory.v1 的 last），
  在提示条上加「回到这一行」；那行不在 / 被筛选隐藏时置灰并写明原因，不静默。
- 不新增第二套记忆（不记滚动位置）、不发请求、不写后端、不碰任何状态字段。
"""
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.store.db import Store
from src.web.app import create_app

ROOT = Path(__file__).resolve().parents[2]
JS_DIR = ROOT / "src" / "web" / "static" / "js"
TOP_JS = JS_DIR / "overview-back-to-top.js"
MEM_JS = JS_DIR / "overview-check-memory.js"
BOOT_JS = JS_DIR / "page-bootstrap.js"
CSS = ROOT / "src" / "web" / "static" / "css" / "app.css"


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "overview.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None)
    return TestClient(app)


def _code(path: Path) -> str:
    """去掉注释行，只留代码 —— 负向断言不能被注释里的字眼骗过。"""
    return "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.strip().startswith("//")
    )


def _top() -> str:
    return _code(TOP_JS)


def _mem() -> str:
    return _code(MEM_JS)


# ---------- 返回顶部 ----------

def test_module_served(client):
    assert client.get("/static/js/overview-back-to-top.js").status_code == 200


def test_mounted_only_on_overview_page():
    boot = BOOT_JS.read_text(encoding="utf-8")
    assert 'import("./overview-back-to-top.js")' in boot
    assert "top.init()" in boot


def test_only_scrolls_its_own_document():
    """嵌在页签 iframe 里时必须只动当前页签：不碰 parent / top / 别的 frame。"""
    code = _top()
    assert "window.scrollTo(" in code
    assert "window.parent" not in code
    assert "window.top" not in code
    assert "frameElement" not in code
    assert "postMessage" not in code


def test_shows_only_after_scrolling_about_one_screen():
    code = _top()
    assert "window.scrollY" in code
    assert "window.innerHeight" in code
    assert "btn.hidden = " in code
    assert 'addEventListener("scroll"' in code


def test_pure_frontend_no_request_no_storage_no_status():
    code = _top()
    assert "fetch(" not in code
    assert "/api/" not in code
    assert "localStorage" not in code and "sessionStorage" not in code
    assert "dataset.status" not in code
    assert "preventDefault" not in code


def test_button_hides_itself_when_it_would_cover_a_row_control():
    """宁可按钮暂时不出现，也不盖住「打开 VPS / 查看 / 删除」这些行内按钮。"""
    code = _top()
    assert "function _coversControl(btn)" in code
    assert "if (_coversControl(btn)) btn.hidden = true;" in code
    for sel in ("[data-vps-open]", ".overview-row__delete", ".overview-row__view", "a.overview-row__id"):
        assert sel in code
    # 窄屏表格横向滚动（不冒泡到 window）也要跟着重算。
    assert 'querySelector(".overview-card")?.addEventListener("scroll"' in code


def test_css_uses_existing_tokens_only():
    css = CSS.read_text(encoding="utf-8")
    start = css.index(".back-to-top {")
    block = css[start:css.index(".page.page--overview { padding-bottom", start)]
    assert "position: fixed" in block
    assert "var(--c-surface)" in block and "var(--c-primary)" in block
    # 宽屏放底部居中：下面只有不可点的单元格，不会盖住行内按钮。
    assert "left: 50%" in block and "translateX(-50%)" in block
    # 窄屏（表格横向滚动）缩成圆钮贴右下角，不引入新配色。
    narrow = css[css.index("@media (max-width: 1100px)", start):]
    assert ".back-to-top" in narrow and ".back-to-top__label { display: none; }" in narrow


def test_css_reserves_room_so_no_row_is_permanently_covered():
    """页面底部留白：滚到底时最后一行在按钮上方，按钮不会永久盖住行内按钮。"""
    css = CSS.read_text(encoding="utf-8")
    assert ".page.page--overview { padding-bottom: 112px; }" in css
    assert ".back-to-top[hidden] { display: none; }" in css


# ---------- 回到上次定位 ----------

def test_bar_has_back_to_last_row_button():
    js = MEM_JS.read_text(encoding="utf-8")
    assert 'button("回到这一行"' in js
    assert "function goLast()" in js
    assert "function lastRow()" in js


def test_back_jumps_to_last_row_and_highlights():
    js = _mem()
    assert "tr.scrollIntoView({ block: \"center\", behavior: \"auto\" });" in js
    assert "flash(tr);" in js


def test_back_is_disabled_with_reason_when_row_not_available():
    """那行不在列表里 / 被筛选隐藏：置灰 + 写明原因，不能静默无反应。"""
    js = _mem()
    assert "back.disabled = true;" in js
    assert "已不在列表里" in js
    assert "被当前筛选隐藏了" in js
    assert "check-memory-bar__hint--warn" in js


def test_bar_follows_filter_changes():
    js = _mem()
    assert 'document.addEventListener("input", renderBar);' in js
    assert 'document.addEventListener("change", renderBar);' in js


def test_no_second_memory_no_scroll_position_stored():
    """只有一份记忆：不新增 localStorage 键、不记滚动位置。"""
    js = _mem()
    assert 'const STORE_KEY = "cgr.checkMemory.v1";' in js
    assert "scrollY" not in js
    assert "sessionStorage" not in js
    keys = set(re.findall(r'localStorage\.\w+\(\s*([A-Za-z_][\w.]*)', js))
    assert keys == {"STORE_KEY"}, keys


def test_existing_memory_behaviour_untouched():
    js = _mem()
    # 「下一个」/「清除标记」/「打开 VPS」都还在，判定口径没变。
    assert 'button("下一个 ▸"' in js
    assert "清除标记" in js and "确认清除？" in js
    assert 'button("打开 VPS"' in js
    assert "preventDefault" not in js and "stopPropagation" not in js
    assert "window.open(" not in js
    assert "fetch(" not in js and "/api/" not in js
