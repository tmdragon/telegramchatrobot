"""项目详情页「VPS 机器」快捷入口：打开 VPS、打码密码 + 显示/复制 + 审计、机器标识、有效期提示。

用真实数据验证（stub，不碰真实表格、不发消息）：
- 已绑机器 → 有「打开 VPS」（href 是机器当前链接）、机器标识（来源 + 对方编号）、打码密码，
  页面里**没有**密码明文；
- 点「显示」→ 接口返回密码并写审计（记账号/会话、机器、项目），审计里没有明文；
- 未绑 → 显示「未分配」，没有按钮；
- 过期/快过期 → 出现「去更新链接」提示。
"""
from datetime import datetime, timezone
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

SHARE = "https://panel.example.invalid/remote/63?type=share&key=REDACTED"
PASSWORD = "SECRETPW-63"


def _project(pid: str = "MZ-M60009") -> Project:
    return Project(
        project_id=pid, project_name="Mriya Fly", status=StatusCode.SECOND_REVIEW,
        status_raw="复审中",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value=pid, column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="VPS虚拟机信息", value="", column_index=2, row_index=2,
                      recognized_as="vps_info"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpspanel.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}))


def _bind(env, **kw):
    body = {"provider": "zhanfu", "share_url": SHARE, "password": PASSWORD, "external_no": "63"}
    body.update(kw)
    machine = env.machines.create(**body)
    env.machines.bind(machine["machine_id"], "MZ-M60009")
    return machine["machine_id"]


def _page(env) -> str:
    return env.http.get("/project/MZ-M60009").text


# ---------- 已绑机器 ----------

def test_panel_has_open_button_machine_identity_and_masked_password(env):
    _bind(env)
    text = _page(env)
    assert "打开 VPS" in text
    import html as _html
    assert f'href="{_html.escape(SHARE, quote=True)}"' in text   # 打开的是机器当前生效的链接
    assert "VPS-001 · 战斧云 · 63" in text                # 机器标识：编号 · 来源 · 对方编号
    assert "••••••" in text                               # 密码默认打码
    assert PASSWORD not in text                           # 明文不进 DOM
    assert "显示" in text and "复制" in text


def test_reveal_returns_password_and_writes_audit_with_project(env):
    mid = _bind(env)
    response = env.http.get(f"/api/vps/machines/{mid}/password",
                            params={"project_id": "MZ-M60009"})
    assert response.status_code == 200
    assert response.json()["password"] == PASSWORD

    entries = env.store.list_review_audit(f"vps:{mid}")
    hit = [e for e in entries if e.action == "vps_password_revealed"]
    assert hit
    assert hit[-1].after == "MZ-M60009"                   # 记了是从哪个项目页看的
    dumped = " ".join(f"{e.actor}{e.action}{e.before}{e.after}{e.error}" for e in entries)
    assert PASSWORD not in dumped                         # 审计里没有明文
    assert SHARE not in dumped


def test_reveal_requires_identity(env):
    mid = _bind(env)
    assert TestClient(env.app).get(f"/api/vps/machines/{mid}/password").status_code == 401


def test_reveal_unknown_machine(env):
    assert env.http.get("/api/vps/machines/VPS-999/password").status_code == 404


# ---------- 未绑机器 ----------

def test_unbound_project_shows_unassigned_and_no_buttons(env):
    text = _page(env)
    assert "未分配" in text
    assert "打开 VPS" not in text
    assert 'data-pw-reveal="' not in text     # 没有渲染出任何「显示」按钮（脚本里的选择器不算）


# ---------- 有效期 ----------

def test_expired_machine_prompts_to_update_link(env):
    _bind(env, expires_at="2000-01-01T00:00:00+00:00")
    text = _page(env)
    assert "expiry-badge--expired" in text
    assert "去「更新链接」更新" in text


def test_soon_machine_prompts_to_update_link(env):
    soon = (datetime.now(timezone.utc) + __import__("datetime").timedelta(days=2)).isoformat()
    _bind(env, expires_at=soon)
    text = _page(env)
    assert "expiry-badge--soon" in text
    assert "去「更新链接」更新" in text


def test_ok_machine_has_no_renew_prompt(env):
    _bind(env, expires_at="2099-01-01T00:00:00+08:00")
    text = _page(env)
    assert "expiry-badge--ok" in text
    assert "去「更新链接」更新" not in text


# ---------- 不变的规则 ----------

def test_binding_rules_and_dropdown_unchanged(env):
    first = _bind(env)
    second = env.machines.create(provider="kuniao", share_url="https://a.invalid",
                                 password="P2", external_no="22")
    conflict = env.http.post(f"/api/vps/machines/{second['machine_id']}/bind",
                             json={"project_id": "MZ-M60009"})
    assert conflict.status_code == 409                      # 一项目一机器仍然生效
    ok = env.http.post(f"/api/vps/machines/{second['machine_id']}/bind",
                       json={"project_id": "MZ-M60009", "rebind": True})
    assert ok.status_code == 200
    assert env.machines.projects_of(second["machine_id"]) == ["MZ-M60009"]
    assert env.machines.projects_of(first) == []
    # 页面上的下拉仍然按绑定回显
    assert f'value="{second["machine_id"]}"' in _page(env)
