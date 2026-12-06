"""提审工作台的"项目产物下载链接"区块。

链接来自表格内容，所以只有 http(s) 才渲染成可点击的 <a>；其它 scheme 当纯文本，
避免表格里的 javascript: 变成页面脚本。
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

NOW = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)


def _client(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())
    cache = ProjectCache()
    app.state.cache = cache
    return TestClient(app, headers={"X-Review-API-Key": "test-key"}), cache


def _project(project_id: str, artifact_value: str | None = None) -> Project:
    fields = [
        Field(name="项目编号", value=project_id, column_index=1, row_index=2,
              recognized_as="project_id"),
    ]
    if artifact_value is not None:
        fields.append(Field(name="AAB下载链接", value=artifact_value, column_index=2,
                            row_index=2, recognized_as="artifact_url"))
    return Project(
        project_id=project_id,
        project_name=f"项目{project_id}",
        status=StatusCode.MAKING,
        status_changed_at=NOW,
        sheets=[SheetView(spreadsheet_id="ss1", sheet_name="项目主表", fields=fields,
                          fetched_at=NOW)],
    )


def test_review_page_lists_artifact_download_link(tmp_path):
    client, cache = _client(tmp_path)
    url = "https://artifacts.invalid/PRJ-001/app.aab"
    cache.replace([_project("PRJ-001", url)])

    response = client.get("/review")

    assert response.status_code == 200
    assert "项目产物下载链接" in response.text
    assert f'href="{url}"' in response.text


def test_review_page_marks_project_without_link_as_not_configured(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-002")])

    response = client.get("/review")

    assert response.status_code == 200
    assert "PRJ-002" in response.text
    assert "未配置" in response.text


def test_review_page_does_not_linkify_non_http_artifact_urls(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-003", "javascript:alert(1)")])

    response = client.get("/review")

    assert response.status_code == 200
    assert 'href="javascript:' not in response.text
    assert "不是 http(s) 链接" in response.text


def test_review_page_ignores_blank_artifact_column(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-004", "   ")])

    response = client.get("/review")

    assert response.status_code == 200
    assert "未配置" in response.text


def _signed(expires: int) -> str:
    return f"https://gp.invalid/d/library?expires={expires}&sig=FAKESIG"


def test_review_page_marks_expired_artifact_link(tmp_path):
    """工作台是"开跑之前"看的地方：过期链接必须一眼可见。"""
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-005", _signed(int(time.time()) - 3600))])

    response = client.get("/review")

    assert response.status_code == 200
    assert "expiry-badge--expired" in response.text
    assert "链接已过期" in response.text


def test_review_page_marks_fresh_artifact_link(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-006", _signed(int(time.time()) + 20 * 3600))])

    response = client.get("/review")

    assert response.status_code == 200
    assert "expiry-badge--ok" in response.text
    assert "有效期剩" in response.text


def test_review_page_shows_no_badge_for_plain_link(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-007", "https://artifacts.invalid/PRJ-007/app.aab")])

    response = client.get("/review")

    assert response.status_code == 200
    assert "expiry-badge" not in response.text


def test_review_page_does_not_badge_non_http_links(tmp_path):
    client, cache = _client(tmp_path)
    cache.replace([_project("PRJ-008", "javascript:alert(1)?expires=1796578357")])

    response = client.get("/review")

    assert response.status_code == 200
    assert "expiry-badge" not in response.text
