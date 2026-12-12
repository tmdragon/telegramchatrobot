from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.sheets.mapping_repo import MappingRepo
from src.sheets.repo import SheetRepo
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache


@pytest.fixture
def client_with_cache():
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []

    store = MagicMock(spec=Store)
    sheet_repo = MagicMock(spec=SheetRepo)
    mapping_repo = MagicMock(spec=MappingRepo)

    app = create_app(cfg, store, sheet_repo, mapping_repo, bot_service=None)
    cache = ProjectCache()
    app.state.cache = cache
    return TestClient(app), cache


def test_overview_empty_state_renders_banner(client_with_cache):
    client, cache = client_with_cache
    cache.replace([])  # cold start empty
    store = MagicMock()
    store.load_latest_snapshot.return_value = None
    client.app.state.store = store
    r = client.get("/")
    assert r.status_code == 200
    assert "无法连接 Google Sheets" in r.text or "暂无项目" in r.text


def test_overview_renders_projects(client_with_cache):
    client, cache = client_with_cache
    p = Project(
        project_id="PRJ-001",
        project_name="项目一",
        status=StatusCode.MAKING,
        status_changed_at=datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc),
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value="PRJ-001", column_index=1, row_index=2, recognized_as="project_id"),
                Field(name="状态", value="制作中", column_index=3, row_index=2, recognized_as="status"),
                Field(name="备注", value="OK", column_index=5, row_index=2, recognized_as=None),
            ],
            fetched_at=datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc),
        )],
    )
    cache.replace([p])
    r = client.get("/")
    assert r.status_code == 200
    assert "PRJ-001" in r.text
    assert "我方制作中" in r.text
    assert "项目一" in r.text


def test_overview_links_to_project_detail(client_with_cache):
    client, cache = client_with_cache
    cache.replace([])
    p = Project(
        project_id="PRJ-002",
        project_name=None,
        status=None,
        status_changed_at=None,
        sheets=[],
    )
    cache.replace([p])
    r = client.get("/")
    assert r.status_code == 200
    assert "/project/PRJ-002" in r.text


def _cached_project(pid: str, package_name):
    return Project(
        project_id=pid,
        project_name=f"项目 {pid}",
        package_name=package_name,
        status=StatusCode.MAKING,
        status_changed_at=datetime(2026, 9, 18, 12, 0, tzinfo=timezone.utc),
        sheets=[],
    )


def test_overview_row_shows_package_name_under_project_name(client_with_cache):
    client, cache = client_with_cache
    cache.replace([_cached_project("PRJ-003", "com.example.prj003")])
    r = client.get("/")
    assert r.status_code == 200
    assert "com.example.prj003" in r.text
    assert 'class="overview-row__package"' in r.text


def test_overview_row_shows_placeholder_when_package_missing(client_with_cache):
    client, cache = client_with_cache
    cache.replace([_cached_project("PRJ-004", None)])
    r = client.get("/")
    assert r.status_code == 200
    # 没登记包名：给个不刺眼的占位，不报错、不留空
    assert 'overview-row__package--empty' in r.text
    assert "未登记" in r.text


def test_overview_live_js_renders_package_for_dynamic_rows():
    """动态新增的行也要带包名，且仍然只有 8 列（不串列）。"""
    js = (Path(__file__).resolve().parent.parent / "src" / "web" / "static" / "js"
          / "overview-live.js").read_text(encoding="utf-8")
    # 第三个参数是本轮新增的「已删除」标记，动态行同样要带上。
    assert '_nameCellHtml(p.project_name || "", p.package_name || "", Boolean(p.deleted))' in js
    assert "overview-row__package--empty" in js


def test_api_projects_gives_chinese_status_label_and_modifier(client_with_cache):
    """动态行要和服务端渲染的行一致：显示名（中文）与徽章 modifier 都由接口给。"""
    client, cache = client_with_cache
    cache.replace([_cached_project("PRJ-005", "com.example.prj005")])

    row = client.get("/api/projects").json()["projects"][0]

    assert row["status"] == "MAKING"
    assert row["status_label"] == "我方制作中"
    assert row["status_modifier"] == "making"


def test_api_projects_unknown_status_falls_back_to_unknown(client_with_cache):
    client, cache = client_with_cache
    cache.replace([Project(
        project_id="PRJ-006", project_name="没有状态", status=None,
        status_changed_at=None, sheets=[],
    )])

    row = client.get("/api/projects").json()["projects"][0]

    assert row["status"] is None
    assert row["status_label"] == "未知"
    assert row["status_modifier"] == "unknown"


def test_live_js_badge_uses_server_label_not_raw_code():
    """状态徽章不能再显示英文原码（WAITING_SUBMIT 这种）。"""
    js = (Path(__file__).resolve().parent.parent / "src" / "web" / "static" / "js"
          / "overview-live.js").read_text(encoding="utf-8")
    assert "status_label" in js and "status_modifier" in js
    assert "_badgeHtml(p.status, p.status_label, p.status_modifier)" in js
    # 旧的「自己把原码转成 slug」写法已经删掉。
    assert 'String(status).toLowerCase().replace(/_/g, "-")' not in js
    assert "${rawName || status}" not in js
