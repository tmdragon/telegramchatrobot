"""详情页「VPS虚拟机信息」行按绑定呈现（不再与绑定矛盾的「未配置」）。

用真实数据验证：
- 表格那一格是「未配置」但项目已绑机器 → 这一行显示机器（编号·来源·对方编号），不出现「未配置」；
- 未绑机器 → 显示「未分配」；
- 每次请求都现查绑定（改绑/解绑后下一次加载立刻变），不是缓存旧值；
- 表格那一格本身没有被改写（sheet_repo.update_cell 一次都没被调用）。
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


def _project(pid: str, vps_cell: str = "") -> Project:
    return Project(
        project_id=pid, project_name=pid, status=StatusCode.SECOND_REVIEW, status_raw="复审中",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value=pid, column_index=1, row_index=2,
                      recognized_as="project_id"),
                # 表格里这一格是空的（旧值），页面以前会显示「未配置」。
                Field(name="VPS虚拟机信息", value=vps_cell, column_index=2, row_index=2,
                      recognized_as="vps_info"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpsrow.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project("MZ-M60009")])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    sheet_repo = MagicMock()
    app = create_app(cfg, store, sheet_repo, MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           sheet_repo=sheet_repo,
                           http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}))


def _row_text(env, project_id: str = "MZ-M60009") -> str:
    """详情页里「VPS虚拟机信息」那一行的文本。"""
    import re

    html = env.http.get(f"/project/{project_id}").text
    match = re.search(r"<tr[^>]*>\s*<td[^>]*>VPS虚拟机信息</td>(.*?)</tr>", html, re.S)
    assert match, "详情页没有找到 VPS虚拟机信息 这一行"
    return match.group(1)


def test_bound_project_row_shows_machine_not_unconfigured(env):
    machine = env.machines.create(provider="zhanfu", share_url="https://panel.invalid/remote/63",
                                 password="PW", external_no="63",
                                 expires_at="2099-01-01T00:00:00+08:00")
    env.machines.bind(machine["machine_id"], "MZ-M60009")

    row = _row_text(env)
    assert "VPS-001" in row
    assert "战斧云" in row and "63" in row
    assert "未配置" not in row            # 不再出现与绑定矛盾的旧值
    assert "未分配" not in row


def test_unbound_project_row_says_unassigned(env):
    row = _row_text(env)
    assert "未分配" in row
    assert "未配置" not in row


def test_row_follows_binding_changes_on_each_load(env):
    first = env.machines.create(provider="kuniao", share_url="https://a.invalid", password="P1")
    second = env.machines.create(provider="zhanfu", share_url="https://b.invalid", password="P2",
                                 external_no="63")
    env.machines.bind(first["machine_id"], "MZ-M60009")
    assert "VPS-001" in _row_text(env)

    # 改绑到另一台（走接口，显式确认改绑）→ 下一次加载立刻变，没有陈旧显示。
    assert env.http.put(f"/api/vps/machines/{second['machine_id']}/projects",
                        json={"project_ids": ["MZ-M60009"], "rebind": True}).status_code == 200
    row = _row_text(env)
    assert "VPS-002" in row and "VPS-001" not in row

    # 解绑 → 立刻回到「未分配」。
    assert env.http.put(f"/api/vps/machines/{second['machine_id']}/projects",
                        json={"project_ids": []}).status_code == 200
    assert "未分配" in _row_text(env)


def test_sheet_cell_is_never_rewritten(env):
    machine = env.machines.create(provider="zhanfu", share_url="https://b.invalid", password="P2")
    env.machines.bind(machine["machine_id"], "MZ-M60009")
    _row_text(env)
    # 只改页面呈现：表格那一格没有被写回。
    assert env.sheet_repo.update_cell.call_count == 0
    assert env.sheet_repo.update_cell_by_header.call_count == 0


def test_row_never_leaks_credentials(env):
    machine = env.machines.create(provider="zhanfu", share_url="https://b.invalid/remote/63",
                                 password="SECRETPW", external_no="63")
    env.machines.bind(machine["machine_id"], "MZ-M60009")
    row = _row_text(env)
    assert "SECRETPW" not in row
    assert "b.invalid" not in row        # 链接也不在这一行里显示


def test_dropdown_and_row_agree(env):
    machine = env.machines.create(provider="zhanfu", share_url="https://b.invalid", password="P2",
                                 external_no="63")
    env.machines.bind(machine["machine_id"], "MZ-M60009")
    html = env.http.get("/project/MZ-M60009").text
    assert f'value="{machine["machine_id"]}"' in html
    assert "selected" in html
    assert machine["machine_id"] in _row_text(env)
