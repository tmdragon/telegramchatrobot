"""第 ③ 步：敏感字段读取收紧（/raw 要身份 + 写审计）。"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

KEY = "correct-token"
VPS_CELL = (
    "https://host.invalid/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)


def _app(tmp_path):
    store = Store(tmp_path / "raw.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([Project(
        project_id="PRJ-1", project_name="Test",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value="PRJ-1", column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="VPS虚拟机信息", value=VPS_CELL, column_index=2, row_index=2,
                      recognized_as="vps_info"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    return app, store


FIELD_ID = "ss1::项目主表::2::2"


def test_raw_requires_identity(tmp_path):
    app, _ = _app(tmp_path)
    anonymous = TestClient(app)
    response = anonymous.get(f"/api/projects/PRJ-1/fields/{FIELD_ID}/raw")
    assert response.status_code == 401
    assert "SECRETKEY" not in response.text
    assert "SECRETPW" not in response.text


def test_raw_with_identity_returns_value_and_writes_audit(tmp_path):
    app, store = _app(tmp_path)
    client = TestClient(app, headers={"X-Review-API-Key": KEY})
    response = client.get(f"/api/projects/PRJ-1/fields/{FIELD_ID}/raw")
    assert response.status_code == 200
    assert "SECRETKEY" in response.json()["value"]
    actions = [e.action for e in store.list_review_audit("field:PRJ-1")]
    assert "secret_field_revealed" in actions


def test_raw_still_rejects_non_secret_fields(tmp_path):
    app, _ = _app(tmp_path)
    client = TestClient(app, headers={"X-Review-API-Key": KEY})
    response = client.get("/api/projects/PRJ-1/fields/ss1::项目主表::2::1/raw")
    assert response.status_code == 400
