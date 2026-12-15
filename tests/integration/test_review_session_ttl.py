"""提审会话有效期 + 登录 cookie 的 max_age（登录体验修复的第三、四处）。

背景：SESSION_TTL 原来是 8 小时，详情页保存 VPS 机器时才发现 401，每天至少中断一次。
现在改成 24 小时，登录下发的 cookie max_age 用同一个值，浏览器不会比服务端先丢 cookie。

这里只核对时长、cookie 与「探测接口只读」，**不碰鉴权方式、权限和 API key 逻辑**。
用 tmp_path 里的临时库，不碰 data/checkgprobot.db，也不发任何 Telegram。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.store.vps_machine import VpsMachineStore
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.review_auth import SESSION_TTL, create_session

KEY = "correct-token"
SHARE = "https://panel.example.invalid/remote/63?type=share&key=REDACTED"
PASSWORD = "SECRETPW-63"


def _project(pid: str = "PRJ-1") -> Project:
    return Project(
        project_id=pid, project_name="Test", status=StatusCode.WAITING_SUBMIT,
        status_raw="待提审",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value=pid, column_index=1, row_index=2,
                      recognized_as="project_id"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "session.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, machines=machines, http=TestClient(app))


# ---------- 第四处：时长与 cookie ----------

def test_session_ttl_is_24_hours():
    assert SESSION_TTL == timedelta(hours=24)


def test_created_session_expires_after_ttl(env):
    now = datetime.now(timezone.utc)
    session = create_session(env.store, "web", now)
    assert session.expires_at - session.created_at == SESSION_TTL


def test_login_cookie_max_age_matches_ttl(env):
    response = env.http.post(
        "/review/login", data={"key": KEY, "actor": "tester"}, follow_redirects=False,
    )
    assert response.status_code == 303
    cookie = response.headers["set-cookie"]
    assert f"Max-Age={int(SESSION_TTL.total_seconds())}" in cookie
    assert "HttpOnly" in cookie


def test_login_still_rejects_wrong_key(env):
    # 鉴权方式没变：密钥不对照样 401。
    response = env.http.post("/review/login", data={"key": "wrong"}, follow_redirects=False)
    assert response.status_code == 401


# ---------- 第二处用到的探测接口：只读、没登录就 401 ----------

def test_probe_endpoint_requires_identity(env):
    anonymous = TestClient(env.app)
    response = anonymous.get("/api/vps/projects/PRJ-1/machines")
    assert response.status_code == 401


def test_probe_endpoint_is_read_only(env):
    machine = env.machines.create(
        provider="zhanfu", share_url=SHARE, password=PASSWORD, external_no="63",
    )
    mid = machine["machine_id"]
    env.machines.bind(mid, "PRJ-1")
    keyed = TestClient(env.app, headers={"X-Review-API-Key": KEY})
    response = keyed.get("/api/vps/projects/PRJ-1/machines")
    assert response.status_code == 200
    assert response.json()["count"] == 1
    assert PASSWORD not in response.text          # 探测只给打码值
    assert env.store.list_review_audit(f"vps:{mid}") == []   # 只读：不写审计
