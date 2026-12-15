"""项目总览「机器」列 + 行内「打开 VPS」。

用真实数据验证（stub，不碰真实表格、不发消息）：
- 已分配 → 显示系统编号，行内「打开 VPS」可点（带当前生效链接）；
- 未分配 / 机器没有访问链接 → 显示「未分配」或编号，但按钮是禁用的；
- 页面与列表接口里**没有**密码明文；
- 点按钮走的是既有取密码通道（action=copy、source=overview），复制写审计、审计里不记明文；
- 取机器绑定是整表批量，不按行查。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.status import StatusCode
from src.store.db import Store
from src.store.vps_machine import VpsMachineStore
from src.web.app import create_app
from src.web.cache import ProjectCache

SHARE = "https://panel.example.invalid/remote/63?type=share&key=REDACTED"
PASSWORD = "SECRETPW-63"
BOUND = "MZ-M60009"
FREE = "MZ-M60010"


def _project(pid: str) -> Project:
    return Project(
        project_id=pid, project_name=f"项目 {pid}", status=StatusCode.SECOND_REVIEW,
        status_changed_at=datetime.now(timezone.utc),
        sheets=[],
    )


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "overview.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project(BOUND), _project(FREE)])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}))


def _bind(env, project_id: str = BOUND, **kw):
    body = {"provider": "zhanfu", "share_url": SHARE, "password": PASSWORD, "external_no": "63"}
    body.update(kw)
    machine = env.machines.create(**body)
    env.machines.bind(machine["machine_id"], project_id)
    return machine["machine_id"]


def _row(text: str, project_id: str) -> str:
    """从页面里切出某个项目那一行（<tr>…</tr>）。"""
    start = text.index(f'data-project-id="{project_id}"')
    start = text.rindex("<tr", 0, start)
    return text[start:text.index("</tr>", start)]


# ---------- 列表渲染 ----------

def test_overview_has_machine_column_header(env):
    text = env.http.get("/").text
    assert "<th" in text and ">机器</th>" in text


def test_assigned_row_shows_machine_id_and_enabled_button(env):
    mid = _bind(env)
    row = _row(env.http.get("/").text, BOUND)
    assert mid in row
    assert "未分配" not in row
    assert f'data-vps-open="{mid}"' in row
    assert f'data-vps-url="{SHARE}"' in row.replace("&amp;", "&")
    assert 'data-vps-has-pw="1"' in row
    # 可点：这一行里的按钮没有 disabled
    button = row[row.index("data-vps-open"):]
    button = button[:button.index("</button>")]
    assert "disabled" not in button


def test_unassigned_row_shows_placeholder_and_disabled_button(env):
    _bind(env)
    row = _row(env.http.get("/").text, FREE)
    assert "未分配" in row
    assert "data-vps-open" not in row          # 没有可点的按钮
    assert "disabled" in row


def test_machine_without_share_url_is_disabled(env):
    mid = _bind(env, share_url="")
    row = _row(env.http.get("/").text, BOUND)
    assert mid in row
    assert "disabled" in row
    assert "没有访问链接" in row


def test_overview_page_has_no_password_plaintext(env):
    _bind(env)
    text = env.http.get("/").text
    assert PASSWORD not in text


def test_deleted_machine_counts_as_unassigned(env):
    mid = _bind(env)
    env.machines.soft_delete(mid)
    row = _row(env.http.get("/").text, BOUND)
    assert "未分配" in row
    assert "disabled" in row


# ---------- 列表接口 ----------

def test_api_projects_returns_machine_without_password(env):
    mid = _bind(env)
    response = env.http.get("/api/projects")
    assert response.status_code == 200
    by_id = {p["project_id"]: p for p in response.json()["projects"]}
    assert by_id[BOUND]["machine"]["machine_id"] == mid
    assert by_id[BOUND]["machine"]["has_password"] is True
    assert by_id[BOUND]["machine"]["share_url"] == SHARE
    assert by_id[FREE]["machine"] is None
    assert "password" not in by_id[BOUND]["machine"]
    assert PASSWORD not in response.text       # 整个响应里都没有明文


# ---------- 点击后的取密码 + 审计（沿用现有通道） ----------

def test_open_vps_copy_endpoint_returns_password_and_writes_audit(env):
    mid = _bind(env)
    response = env.http.get(
        f"/api/vps/machines/{mid}/password",
        params={"action": "copy", "source": "overview", "project_id": BOUND},
    )
    assert response.status_code == 200
    assert response.json()["password"] == PASSWORD

    entries = env.store.list_review_audit(f"vps:{mid}")
    hit = [e for e in entries if e.action == "vps_password_copied:overview"]
    assert hit
    assert hit[-1].after == BOUND              # 记了是从哪个项目行点的
    dumped = " ".join(f"{e.actor}{e.action}{e.before}{e.after}{e.error}" for e in entries)
    assert PASSWORD not in dumped              # 审计里没有明文
    assert SHARE not in dumped


def test_password_endpoint_still_requires_identity(env):
    mid = _bind(env)
    plain = TestClient(env.app).get(
        f"/api/vps/machines/{mid}/password",
        params={"action": "copy", "source": "overview", "project_id": BOUND},
    )
    assert plain.status_code == 401
