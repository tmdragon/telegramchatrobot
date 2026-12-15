"""vps_info 凭据屏蔽与按需显示：识别、冷启动、接口、模板、写入。

VPS 列的值可能包含 URL、密码和 key。它必须：
1. 被 SheetRepo 和冷启动 hydrate 两条路径都识别为 vps_info；
2. 在项目详情接口和页面上只显示"已配置/未配置"，不出现原值；
3. 可以编辑，但原值只在点了"显示/编辑"时由专用接口按需返回，写入响应同样不回原值。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.sheets.parser import VPS_INFO_CANDIDATES, HeaderDetector
from src.sheets.repo import WriteVerificationError
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import LOCKED_RECOGNIZED_AS, SECRET_RECOGNIZED_AS, ProjectCache
from src.web.routes.pages import _hydrate_from_store

SECRET = "https://host.invalid/remote?key=SECRET password=SECRET"
NOW = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
VPS_FIELD_ID = "ss1::项目主表::2::2"
PID_FIELD_ID = "ss1::项目主表::2::1"


def _app():
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    sheet_repo = MagicMock()
    app = create_app(cfg, MagicMock(), sheet_repo, MagicMock(), bot_service=None)
    cache = ProjectCache()
    app.state.cache = cache
    return TestClient(app), cache, sheet_repo


def _project(value: str = SECRET) -> Project:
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
                Field(name="VPS虚拟机信息", value=value, column_index=2, row_index=2,
                      recognized_as="vps_info"),
            ],
            fetched_at=NOW,
        )],
    )


def test_vps_candidates_are_declared_and_detected():
    assert "VPS虚拟机信息" in VPS_INFO_CANDIDATES
    detector = HeaderDetector(["项目编号", "VPS虚拟机信息"])
    assert detector.find_column(VPS_INFO_CANDIDATES) == 2


def test_vps_info_is_secret_and_now_read_only():
    assert "vps_info" in SECRET_RECOGNIZED_AS
    # 第 ② 步：机器表（/vps）是唯一来源，表格这一列退化为只读展示。
    assert "vps_info" in LOCKED_RECOGNIZED_AS


def test_cold_start_hydrate_recognises_vps_info(tmp_path):
    """冷启动（服务重启、首次刷新之前）也必须认出 vps_info，否则屏蔽和锁定全部失效。"""
    store = Store(tmp_path / "probe.db")
    store.init_schema()
    rows = [
        ["项目编号", "项目名称", "VPS虚拟机信息"],
        ["PRJ-001", "项目一", SECRET],
    ]
    store.save_sheet_snapshot("ss1", "项目主表", NOW, json.dumps(rows, ensure_ascii=False), None)

    cfg = MagicMock()
    sheet = MagicMock()
    sheet.id = "ss1"
    sheet.name = "项目主表"
    cfg.spreadsheets = [sheet]

    projects = _hydrate_from_store(store, cfg)
    fields = [f for p in projects for sv in p.sheets for f in sv.fields]
    vps_fields = [f for f in fields if f.name == "VPS虚拟机信息"]
    assert len(vps_fields) == 1
    assert vps_fields[0].recognized_as == "vps_info"


def test_project_detail_api_never_returns_the_vps_value():
    client, cache, _ = _app()
    cache.replace([_project()])

    response = client.get("/api/projects/PRJ-001")

    assert response.status_code == 200
    assert SECRET not in response.text
    assert "SECRET" not in response.text
    fields = response.json()["project"]["sheets"][0]["fields"]
    vps = next(f for f in fields if f["recognized_as"] == "vps_info")
    assert vps["value"] == "已配置"
    assert vps["secret"] is True
    assert vps["editable"] is False


def test_project_detail_api_reports_an_empty_vps_column_as_not_configured():
    client, cache, _ = _app()
    cache.replace([_project("   ")])

    fields = client.get("/api/projects/PRJ-001").json()["project"]["sheets"][0]["fields"]
    vps = next(f for f in fields if f["recognized_as"] == "vps_info")
    assert vps["value"] == "未配置"


def test_project_page_does_not_render_the_vps_value():
    client, cache, _ = _app()
    cache.replace([_project()])

    page = client.get("/project/PRJ-001")

    assert page.status_code == 200
    assert SECRET not in page.text
    assert "SECRET" not in page.text
    # 页面标记它是敏感字段，编辑时才去后端取原值。
    assert 'data-secret="true"' in page.text


def test_raw_endpoint_requires_identity_and_only_serves_secret_fields():
    """第 ③ 步：/raw 过去没有应用层鉴权，现在要提审工作台身份。"""
    client, cache, _ = _app()
    cache.replace([_project()])

    anonymous = client.get(f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}/raw")
    assert anonymous.status_code == 401
    assert "SECRET" not in anonymous.text

    client.app.state.review_api_key = "test-key"
    revealed = client.get(
        f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}/raw",
        headers={"X-Review-API-Key": "test-key"},
    )
    assert revealed.status_code == 200
    assert revealed.json()["value"] == SECRET

    not_secret = client.get(f"/api/projects/PRJ-001/fields/{PID_FIELD_ID}/raw",
                             headers={"X-Review-API-Key": "test-key"})
    assert not_secret.status_code == 400
    assert "SECRET" not in not_secret.text

    missing = client.get("/api/projects/PRJ-001/fields/ss1::项目主表::9::9/raw",
                         headers={"X-Review-API-Key": "test-key"})
    assert missing.status_code == 404

    unknown_project = client.get(f"/api/projects/PRJ-NOPE/fields/{VPS_FIELD_ID}/raw",
                                 headers={"X-Review-API-Key": "test-key"})
    assert unknown_project.status_code == 404


def test_vps_field_can_be_edited_and_the_response_stays_masked(client=None):
    """第 ② 步：表格里的 VPS 列只读，内联编辑直接被锁挡掉（400）。"""
    client, cache, _ = _app()
    cache.replace([_project()])
    response = client.put(
        f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}",
        json={"new_value": "https://new.invalid/remote?key=NEW"},
    )
    assert response.status_code == 400
    assert "locked" in response.json()["detail"]
    assert "SECRET" not in response.text


def test_failed_vps_write_returns_a_masked_original_value(client=None):
    """第 ② 步：表格里的 VPS 列只读，内联编辑直接被锁挡掉（400）。"""
    client, cache, _ = _app()
    cache.replace([_project()])
    response = client.put(
        f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}",
        json={"new_value": "https://new.invalid/remote?key=NEW"},
    )
    assert response.status_code == 400
    assert "locked" in response.json()["detail"]
    assert "SECRET" not in response.text


def test_project_id_stays_locked():
    client, cache, _ = _app()
    cache.replace([_project()])

    response = client.put(
        f"/api/projects/PRJ-001/fields/{PID_FIELD_ID}", json={"new_value": "PRJ-999"}
    )

    assert response.status_code == 400
    assert "locked" in response.json()["detail"]


# ---------- 分享链接有效期徽章 ----------

# 同样的凭据结构，但带一个早已过去的有效期：徽章状态不依赖"现在"，测试才稳定。
EXPIRED_CELL = (
    "https://host.invalid/remote?key=SECRET 访问密码：SECRET 链接有效期至：2000-01-01 00:00:00"
)


def test_project_page_row_follows_binding_not_the_sheet_cell():
    """2026-12-08 起这一行按**机器绑定**呈现：表格那一格只读，不再决定显示内容。

    表格里那格即使写着过期链接，页面也不再显示它的徽章（否则会和绑定矛盾）；
    那格本身的状态仍然可以从 /vps-access 接口拿到（见下一个用例）。
    """
    client, cache, _ = _app()
    cache.replace([_project(EXPIRED_CELL)])

    page = client.get("/project/PRJ-001")

    assert page.status_code == 200
    assert "未分配" in page.text          # 没绑机器 → 明确写未分配
    assert "已过期" not in page.text       # 不再显示表格那一格的过期徽章
    assert "expiry-badge--expired" not in page.text
    # 凭据不进 DOM。
    assert "SECRET" not in page.text
    assert "2000-01-01" not in page.text


def test_incomplete_cell_status_still_available_via_vps_access_endpoint():
    """表格那一格不完整时，页面行不再显示它（改按绑定呈现），但接口仍如实报告。"""
    client, cache, _ = _app()
    cache.replace([_project()])

    page = client.get("/project/PRJ-001")
    assert "vps_info 不完整" not in page.text
    assert "未分配" in page.text
    assert "SECRET" not in page.text

    response = client.get(f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}/vps-access")
    assert response.status_code == 200
    assert response.json()["state"] == "invalid"
    assert "SECRET" not in response.text


def test_vps_access_endpoint_returns_status_only():
    client, cache, _ = _app()
    cache.replace([_project(EXPIRED_CELL)])

    response = client.get(f"/api/projects/PRJ-001/fields/{VPS_FIELD_ID}/vps-access")

    assert response.status_code == 200
    body = response.json()
    assert body["state"] == "expired"
    assert "已过期" in body["text"]
    assert "SECRET" not in response.text
    assert "2000-01-01" not in response.text


def test_vps_access_endpoint_rejects_other_fields():
    client, cache, _ = _app()
    cache.replace([_project()])

    not_vps = client.get(f"/api/projects/PRJ-001/fields/{PID_FIELD_ID}/vps-access")
    assert not_vps.status_code == 400
    assert "SECRET" not in not_vps.text

    missing = client.get("/api/projects/PRJ-001/fields/ss1::项目主表::9::9/vps-access")
    assert missing.status_code == 404

    unknown_project = client.get(f"/api/projects/PRJ-NOPE/fields/{VPS_FIELD_ID}/vps-access")
    assert unknown_project.status_code == 404
