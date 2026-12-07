"""POST /api/projects/{id}/artifact-link：现场向 gp-packer 要公开下载链接。

用户定的方案是"不落库、自动化跑之前现场调接口"，所以这里重点钉住三件事：
1. 拿到链接后**什么都不写**（不写 store、不写 sheet）；
2. 错误语义按官方文档映射（403 = 没有 files 授权，404 = 没有该类型构建，429 = 限流）；
3. 项目编号原样传给 gp-packer（服务端自己做大小写不敏感匹配）。
"""
from __future__ import annotations

import unittest.mock as mock

import pytest
from fastapi.testclient import TestClient

from src.gp_packer import (
    GpPackerAuthError,
    GpPackerClient,
    GpPackerError,
    GpPackerNotFound,
    GpPackerRateLimited,
)
from src.web.app import create_app

LINK = {
    "url": "https://gp.invalid/d/kl-1090/aab?sig=FAKESIG0000000000",
    "appid": "kl-1090",
    "filetype": "aab",
    "filename": "kl-1090-release.aab",
    "size": 41234567,
    "sha256": "9f2c" + "0" * 60,
    "modified_at": "2026-10-20T08:11:02",
}


def _make_app(client, store=None):
    cfg = mock.MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, store or mock.MagicMock(), mock.MagicMock(), mock.MagicMock(), bot_service=None)
    app.state.gp_packer_client = client
    return app


def _client_returning(payload=LINK):
    client = mock.MagicMock(spec=GpPackerClient)
    client.get_public_link = mock.AsyncMock(return_value=payload)
    return client


def _client_raising(exc):
    client = mock.MagicMock(spec=GpPackerClient)
    client.get_public_link = mock.AsyncMock(side_effect=exc)
    return client


# ---------- 成功 ----------

def test_artifact_link_returns_url_and_build_metadata():
    app = _make_app(_client_returning())
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 200
    body = r.json()
    assert body["project_id"] == "KL-1090"
    assert body["url"] == LINK["url"]
    assert body["filename"] == LINK["filename"]
    assert body["sha256"] == LINK["sha256"]
    assert body["size"] == LINK["size"]


def test_artifact_link_passes_project_id_verbatim_and_defaults_to_aab():
    client = _client_returning()
    app = _make_app(client)
    TestClient(app).post("/api/projects/KL-1090/artifact-link")

    client.get_public_link.assert_awaited_once_with("KL-1090", type_="aab")


def test_artifact_link_accepts_apk_type():
    client = _client_returning({**LINK, "filetype": "apk"})
    app = _make_app(client)
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link?type=apk")

    assert r.status_code == 200
    client.get_public_link.assert_awaited_once_with("KL-1090", type_="apk")


def test_artifact_link_writes_nothing():
    """用户选的是"不落库"：拿到链接后不许碰 store / sheet_repo。"""
    store = mock.MagicMock()
    app = _make_app(_client_returning(), store=store)
    sheet_repo = app.state.sheet_repo

    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 200
    assert store.method_calls == []
    assert sheet_repo.method_calls == []


# ---------- 参数与配置 ----------

def test_artifact_link_rejects_unsupported_type_without_calling_gp_packer():
    client = _client_returning()
    app = _make_app(client)
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link?type=zip")

    assert r.status_code == 400
    client.get_public_link.assert_not_awaited()


def test_artifact_link_returns_503_when_client_not_configured():
    app = _make_app(None)
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 503
    assert "not configured" in r.json()["detail"]


# ---------- 错误映射（按官方文档语义） ----------

def test_artifact_link_maps_403_to_missing_files_grant():
    app = _make_app(_client_raising(GpPackerAuthError("forbidden", status=403, detail="forbidden")))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 403
    assert "files" in r.json()["detail"]


def test_artifact_link_maps_401_to_502_token_unusable():
    app = _make_app(_client_raising(GpPackerAuthError("token revoked", status=401, detail="token revoked")))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 502
    assert "token revoked" in r.json()["detail"]


def test_artifact_link_maps_404_to_no_build_of_that_type():
    app = _make_app(_client_raising(GpPackerNotFound("not found", status=404, detail="not found")))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 404
    assert "aab" in r.json()["detail"]


def test_artifact_link_maps_rate_limit_to_429():
    app = _make_app(_client_raising(GpPackerRateLimited("rate limit exceeded", status=429)))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 429


def test_artifact_link_maps_transport_error_to_502():
    app = _make_app(_client_raising(GpPackerError("request failed: ConnectError")))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 502


def test_artifact_link_maps_unexpected_error_to_500():
    app = _make_app(_client_raising(RuntimeError("boom")))
    r = TestClient(app).post("/api/projects/KL-1090/artifact-link")

    assert r.status_code == 500


# ---------- 页面 ----------

def test_project_detail_page_offers_a_button_per_artifact_type():
    from src.models.project import Field, Project, SheetView
    from src.models.status import StatusCode
    from src.web.cache import ProjectCache
    from datetime import datetime, timezone

    app = _make_app(None)
    cache = ProjectCache()
    app.state.cache = cache
    cache.replace([Project(
        project_id="KL-1090",
        project_name="项目KL-1090",
        status=StatusCode.MAKING,
        status_changed_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(name="项目编号", value="KL-1090", column_index=1, row_index=2,
                          recognized_as="project_id")],
            fetched_at=datetime(2026, 12, 7, tzinfo=timezone.utc),
        )],
    )])

    r = TestClient(app).get("/project/KL-1090")

    assert r.status_code == 200
    # AAB 与 APK 各一个按钮，各自带上自己的类型（JS 靠它决定 ?type=）
    assert r.text.count('class="artifact-link-btn"') == 2
    assert 'data-artifact-type="aab"' in r.text
    assert 'data-artifact-type="apk"' in r.text
    assert "获取 AAB 下载地址" in r.text
    assert "获取 APK 下载地址" in r.text
    # 按钮不能带 hash 刷新的类，否则点一下会顺带触发 hash 刷新
    assert "hash-refresh-btn artifact-link-btn" not in r.text
    assert "artifact-link-btn hash-refresh-btn" not in r.text
