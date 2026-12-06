"""产物下载链接列（artifact_url）的识别：读表路径与冷启动都必须认出来。

提审产物落地要从这一列取下载链接。冷启动（服务重启、首次刷新之前）如果认不出，
下载动作就找不到链接——和阶段 0.5 的 vps_info 明文回显是同一类"两条路径不一致"的问题。
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from unittest.mock import MagicMock
from urllib.parse import quote

from fastapi.testclient import TestClient

from src.config import SpreadsheetConfig
from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.sheets.parser import ARTIFACT_URL_CANDIDATES, HeaderDetector
from src.sheets.repo import SheetRepo
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.routes.pages import _hydrate_from_store

NOW = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)
URL = "https://artifacts.invalid/PRJ-001/app.aab?token=abc"


def test_artifact_url_candidates_are_declared_and_detected():
    assert "AAB下载链接" in ARTIFACT_URL_CANDIDATES
    assert "下载链接" in ARTIFACT_URL_CANDIDATES
    detector = HeaderDetector(["项目编号", "AAB下载链接"])
    assert detector.find_column(ARTIFACT_URL_CANDIDATES) == 2


def test_fetch_all_tags_artifact_url_field():
    fake_ws = MagicMock()
    fake_ws.title = "项目主表"
    fake_ws.get_all_values.return_value = [
        ["项目编号", "项目名称", "AAB下载链接"],
        ["PRJ-001", "项目一", URL],
    ]
    fake_client = MagicMock()
    fake_client.open_by_key.return_value.worksheet.return_value = fake_ws

    projects = SheetRepo(fake_client).fetch_all([
        SpreadsheetConfig(id="ss1", name="项目主表", role="master"),
    ])

    fields = {f.recognized_as: f.value for f in projects[0].sheets[0].fields}
    assert fields["artifact_url"] == URL


def test_cold_start_hydrate_recognises_artifact_url(tmp_path):
    store = Store(tmp_path / "probe.db")
    store.init_schema()
    rows = [
        ["项目编号", "项目名称", "AAB下载链接"],
        ["PRJ-001", "项目一", URL],
    ]
    store.save_sheet_snapshot("ss1", "项目主表", NOW, json.dumps(rows, ensure_ascii=False), None)

    cfg = MagicMock()
    sheet = MagicMock()
    sheet.id = "ss1"
    sheet.name = "项目主表"
    cfg.spreadsheets = [sheet]

    projects = _hydrate_from_store(store, cfg)

    fields = [f for p in projects for sv in p.sheets for f in sv.fields]
    artifact_fields = [f for f in fields if f.name == "AAB下载链接"]
    assert len(artifact_fields) == 1
    assert artifact_fields[0].recognized_as == "artifact_url"
    assert artifact_fields[0].value == URL


def _app():
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock(), bot_service=None)
    cache = ProjectCache()
    app.state.cache = cache
    return TestClient(app), cache


def _project_with_artifact_url() -> Project:
    return Project(
        project_id="PRJ-001",
        project_name="项目一",
        status=StatusCode.MAKING,
        status_changed_at=NOW,
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value="PRJ-001", column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="AAB下载链接", value=URL, column_index=2, row_index=2,
                      recognized_as="artifact_url"),
            ],
            fetched_at=NOW,
        )],
    )


def test_project_detail_api_returns_artifact_url_unmasked():
    """下载地址不是凭据列：详情接口原样返回且可编辑——这是用户手工填的地方。"""
    client, cache = _app()
    cache.replace([_project_with_artifact_url()])

    response = client.get("/api/projects/PRJ-001")

    assert response.status_code == 200
    fields = response.json()["project"]["sheets"][0]["fields"]
    artifact = next(f for f in fields if f["recognized_as"] == "artifact_url")
    assert artifact["value"] == URL
    assert artifact["secret"] is False
    assert artifact["editable"] is True


def test_project_detail_page_shows_artifact_url():
    """项目详情页要能看到这一列。"""
    client, cache = _app()
    cache.replace([_project_with_artifact_url()])

    response = client.get("/project/PRJ-001")

    assert response.status_code == 200
    assert "AAB下载链接" in response.text
    assert URL in response.text


def _project_with_signed_url(expires: int) -> Project:
    signed = f"https://gp.invalid/d/library?expires={expires}&sig=FAKESIG"
    return Project(
        project_id="PRJ-001",
        project_name="项目一",
        status=StatusCode.MAKING,
        status_changed_at=NOW,
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value="PRJ-001", column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="AAB下载链接", value=signed, column_index=2, row_index=2,
                      recognized_as="artifact_url"),
            ],
            fetched_at=NOW,
        )],
    )


def test_project_detail_page_marks_expired_artifact_link():
    """过期链接必须在详情页上直接标出来，不能等下载 403 才发现。"""
    client, cache = _app()
    cache.replace([_project_with_signed_url(int(time.time()) - 3600)])

    response = client.get("/project/PRJ-001")

    assert response.status_code == 200
    assert "expiry-badge--expired" in response.text
    assert "链接已过期" in response.text


def test_project_detail_page_marks_fresh_artifact_link():
    client, cache = _app()
    cache.replace([_project_with_signed_url(int(time.time()) + 20 * 3600)])

    response = client.get("/project/PRJ-001")

    assert response.status_code == 200
    assert "expiry-badge--ok" in response.text
    assert "有效期剩" in response.text


def test_project_detail_page_shows_no_badge_for_plain_link():
    """没有 expires 的普通直链不渲染徽章，免得满屏"未知"。"""
    client, cache = _app()
    cache.replace([_project_with_artifact_url()])

    response = client.get("/project/PRJ-001")

    assert response.status_code == 200
    assert "expiry-badge" not in response.text


def _expiry_endpoint(client, field_id: str):
    return client.get(f"/api/projects/PRJ-001/fields/{quote(field_id, safe='')}/expiry")


def test_expiry_endpoint_returns_badge_data_for_artifact_field():
    """内联编辑换链接后，JS 靠这个接口重算徽章；判定逻辑只在服务端一份。"""
    client, cache = _app()
    cache.replace([_project_with_signed_url(int(time.time()) - 7200)])

    response = _expiry_endpoint(client, "ss1::项目主表::2::2")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "expired"
    assert "链接已过期" in body["text"]
    assert "FAKESIG" not in str(body)


def test_expiry_endpoint_rejects_non_artifact_field():
    client, cache = _app()
    cache.replace([_project_with_signed_url(int(time.time()) + 3600)])

    response = _expiry_endpoint(client, "ss1::项目主表::2::1")

    assert response.status_code == 400


def test_expiry_endpoint_404s_unknown_field():
    client, cache = _app()
    cache.replace([_project_with_signed_url(int(time.time()) + 3600)])

    response = _expiry_endpoint(client, "ss1::项目主表::9::9")

    assert response.status_code == 404
