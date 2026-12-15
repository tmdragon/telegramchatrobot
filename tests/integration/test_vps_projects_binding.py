"""VPS 管理：添加时带关联项目、编号存在性校验、一项目一机器的改绑、行内编辑。

全部 stub：不碰真实表格、不连 VPS、不发消息。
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


def _project(pid: str, status: StatusCode | None) -> Project:
    return Project(project_id=pid, project_name=pid, status=status,
                   status_raw=status.value if status else None)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vps3.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([
        _project("MD-0853", StatusCode.SECOND_REVIEW),
        _project("K1-242", StatusCode.PUBLISHED),
        _project("PRJ-3", StatusCode.SUBMITTING),
    ])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}))


def _create(env, project_ids=None, rebind=False, share="https://m.invalid/rdp"):
    body = {"provider": "kuniao", "share_url": share, "password": "PW",
            "external_no": "35"}
    if project_ids is not None:
        body["project_ids"] = project_ids
        body["rebind"] = rebind
    return env.http.post("/api/vps/machines", json=body)


# ---------- 添加时带关联项目 ----------

def test_create_with_projects_binds_them(env):
    response = _create(env, ["MD-0853", "K1-242"])
    assert response.status_code == 201
    body = response.json()
    mid = body["machine_id"]
    assert env.machines.projects_of(mid) == ["K1-242", "MD-0853"]
    assert sorted(body["projects"]) == ["K1-242", "MD-0853"]


def test_create_dedupes_and_ignores_blank_project_ids(env):
    response = _create(env, ["MD-0853", " MD-0853 ", "", "  "])
    assert response.status_code == 201
    mid = response.json()["machine_id"]
    assert env.machines.projects_of(mid) == ["MD-0853"]


def test_create_rejects_unknown_project_and_creates_nothing(env):
    response = _create(env, ["MD-0853", "NOPE-999"])
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert detail["unknown_projects"] == ["NOPE-999"]
    # 不能静默建一条绑不上的记录。
    assert env.machines.list_machines() == []
    assert env.http.get("/api/vps/machines").json()["machines"] == []


# ---------- 一项目一机器 / 改绑 ----------

def test_project_already_bound_requires_explicit_rebind(env):
    first = _create(env, ["MD-0853"]).json()["machine_id"]

    conflict = _create(env, ["MD-0853"], share="https://second.invalid/rdp")
    assert conflict.status_code == 409
    detail = conflict.json()["detail"]
    assert detail["conflicts"] == [{"project_id": "MD-0853", "current_machine_id": first}]
    # 没有静默覆盖：机器没建、绑定没动。
    assert len(env.machines.list_machines()) == 1
    assert env.machines.projects_of(first) == ["MD-0853"]

    # 明确确认改绑后才动。
    moved = _create(env, ["MD-0853"], rebind=True, share="https://second.invalid/rdp")
    assert moved.status_code == 201
    second = moved.json()["machine_id"]
    assert env.machines.projects_of(second) == ["MD-0853"]
    assert env.machines.projects_of(first) == []      # 旧机器不再关联它


def test_bind_endpoint_also_enforces_one_machine_per_project(env):
    first = _create(env, ["MD-0853"]).json()["machine_id"]
    second = _create(env, []).json()["machine_id"]

    conflict = env.http.post(f"/api/vps/machines/{second}/bind",
                             json={"project_id": "MD-0853"})
    assert conflict.status_code == 409
    assert env.machines.projects_of(first) == ["MD-0853"]

    ok = env.http.post(f"/api/vps/machines/{second}/bind",
                       json={"project_id": "MD-0853", "rebind": True})
    assert ok.status_code == 200
    assert env.machines.projects_of(second) == ["MD-0853"]
    assert env.machines.projects_of(first) == []


# ---------- 行内编辑项目 ----------

def test_edit_projects_replaces_the_set(env):
    mid = _create(env, ["MD-0853", "K1-242"]).json()["machine_id"]

    response = env.http.put(f"/api/vps/machines/{mid}/projects",
                            json={"project_ids": ["PRJ-3"]})

    assert response.status_code == 200
    assert env.machines.projects_of(mid) == ["PRJ-3"]      # 增 PRJ-3、删 MD-0853/K1-242
    assert response.json()["projects"] == ["PRJ-3"]


def test_edit_projects_rejects_unknown_id_and_changes_nothing(env):
    mid = _create(env, ["MD-0853"]).json()["machine_id"]
    response = env.http.put(f"/api/vps/machines/{mid}/projects",
                            json={"project_ids": ["MD-0853", "NOPE-1"]})
    assert response.status_code == 400
    assert response.json()["detail"]["unknown_projects"] == ["NOPE-1"]
    assert env.machines.projects_of(mid) == ["MD-0853"]     # 原绑定没被动


def test_edit_projects_rebind_flow(env):
    first = _create(env, ["MD-0853"]).json()["machine_id"]
    second = _create(env, []).json()["machine_id"]

    conflict = env.http.put(f"/api/vps/machines/{second}/projects",
                            json={"project_ids": ["MD-0853"]})
    assert conflict.status_code == 409
    assert env.machines.projects_of(first) == ["MD-0853"]

    ok = env.http.put(f"/api/vps/machines/{second}/projects",
                      json={"project_ids": ["MD-0853"], "rebind": True})
    assert ok.status_code == 200
    assert env.machines.projects_of(second) == ["MD-0853"]
    assert env.machines.projects_of(first) == []


# ---------- 占用刷新 ----------

def test_occupancy_and_project_details_refresh_after_edit(env):
    mid = _create(env, ["K1-242"]).json()["machine_id"]
    listing = env.http.get("/api/vps/machines").json()["machines"][0]
    assert listing["occupied"] is False
    detail = listing["project_details"][0]
    assert detail["project_id"] == "K1-242"
    assert detail["status_label"] == "已发布"
    assert detail["occupied"] is False

    # 换成在审核的项目 → 立即变占用，并给出原因。
    env.http.put(f"/api/vps/machines/{mid}/projects", json={"project_ids": ["MD-0853"]})
    listing = env.http.get("/api/vps/machines").json()["machines"][0]
    assert listing["occupied"] is True
    assert listing["occupying_projects"] == ["MD-0853"]
    detail = listing["project_details"][0]
    assert detail["status_label"] == "复审中" and detail["occupied"] is True
    assert "复审中" in detail["reason"]

    # 占用中的机器不能删。
    assert env.http.delete(f"/api/vps/machines/{mid}").status_code == 409


# ---------- 页面 ----------

def test_page_has_project_input_and_row_edit_entry(env):
    mid = _create(env, ["MD-0853"]).json()["machine_id"]
    text = env.http.get("/vps").text
    assert 'id="vps-projects"' in text
    assert "关联项目" in text
    assert "一个项目只能绑一台机器" in text
    assert "data-projects-open=" in text      # 行内编辑入口由 JS 按行渲染
    assert "编辑项目" in text
    assert "data-picker-input" in text      # 搜索选择器的输入框
    assert "发给 Agent" not in text
    assert "交由人工处理" not in text
