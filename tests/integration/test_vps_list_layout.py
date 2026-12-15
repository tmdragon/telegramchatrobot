"""机器列表页排版：链接单行省略、表头/按钮不折行、窄屏横向滚动、备注列全空时收起。

只锁排版相关的标记与样式规则——功能、数据、字段含义都不动。
"""
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

KEY = "correct-token"


@pytest.fixture
def http(tmp_path):
    store = Store(tmp_path / "layout.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = ProjectCache()
    return TestClient(app, headers={"X-Review-API-Key": KEY})


def test_table_is_wrapped_so_narrow_windows_scroll_instead_of_breaking(http):
    text = http.get("/vps").text
    assert 'class="vps-table-wrap"' in text


def test_note_column_is_marked_so_it_can_collapse_when_all_empty(http):
    text = http.get("/vps").text
    assert "data-note-col" in text


def test_link_cell_keeps_the_full_url_in_title(http):
    """链接显示成单行省略，完整链接仍要拿得到（悬停提示 + 点击新标签页打开）。"""
    text = http.get("/vps").text
    assert 'class="vps-url"' in text
    assert "（点击在新标签页打开）" in text


def test_stylesheet_keeps_headers_buttons_and_links_on_one_line(http):
    css = http.get("/static/css/app.css").text
    assert ".vps-table th { white-space: nowrap; }" in css          # 表头不折行
    assert ".vps-url a" in css and "text-overflow: ellipsis" in css  # 链接单行省略
    assert ".vps-del-btn, .vps-projects-open, .vps-share-open, .vps-reveal-btn { white-space: nowrap; }" in css
    assert "vertical-align: bottom" in css                          # 三个操作按钮贴行底对齐
    assert ".vps-table-wrap { max-width: 100%; overflow-x: auto; }" in css


def test_all_machine_columns_are_still_present(http):
    """排版改动不能把任何一列弄丢。"""
    text = http.get("/vps").text
    for header in ("系统编号", "来源", "对方编号", "访问链接", "访问密码", "有效期",
                   "关联项目", "客户来源分布", "占用情况", "备注", "操作"):
        assert header in text
