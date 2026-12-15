"""内部页签外壳（/shell）路由与静态资源的冒烟测试。"""
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.web.app import create_app

STATIC_JS = Path("src/web/static/js")


def _client() -> TestClient:
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock(), bot_service=None)
    return TestClient(app)


def test_shell_route_renders_tab_shell():
    r = _client().get("/shell")
    assert r.status_code == 200
    assert 'id="tabbar-tabs"' in r.text
    assert 'id="shell-frames"' in r.text
    assert "/static/js/shell.js" in r.text
    # 菜单与页面里那份共用同一个 partial
    assert 'class="sidebar__link"' in r.text


def test_pages_still_open_standalone():
    """页面地址照旧能直接打开：带侧边栏、带「在不在壳里」的判定脚本。"""
    r = _client().get("/")
    assert r.status_code == 200
    assert 'class="sidebar__link"' in r.text
    assert "is-framed" in r.text


@pytest.mark.skipif(shutil.which("node") is None, reason="机器上没有 node，跳过 JS 语法检查")
def test_shell_js_parses():
    for name in ("shell.js", "shell-state.js", "shell-tabbar.js", "shell-links.js",
                 "shell-status.js", "tab-client.js"):
        result = subprocess.run(
            ["node", "--check", str(STATIC_JS / name)],
            capture_output=True, text=True, encoding="utf-8", timeout=20,
        )
        assert result.returncode == 0, f"{name}: {result.stderr}"


def test_overview_project_link_opens_new_tab():
    """总览点进项目详情：详情另开页签、总览页签不动（外壳接管这个链接）。"""
    js = (STATIC_JS / "shell-links.js").read_text(encoding="utf-8")
    assert "/project/" in js or "PROJECT_PATH" in js
    assert "isOverview" in js
    shell = (STATIC_JS / "shell.js").read_text(encoding="utf-8")
    assert "wireProjectLinks" in shell


def test_page_modules_stop_polling_in_background_tabs():
    """后台页签不轮询：两个轮询模块都要认 cgr:tab-active。"""
    for name in ("auto-refresh.js", "overview-live.js"):
        js = (STATIC_JS / name).read_text(encoding="utf-8")
        assert "cgr:tab-active" in js, name
