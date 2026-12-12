"""客户来源分布：列表 / 选择器 / 详情页只做提示，**不拦绑定**。

用真实数据验证（stub，不碰真实表格、不发消息）：
- 列表接口每台机器带来源分布（数量、级别、最集中的来源）；
- 选择器预览接口与列表口径一致；
- 搜索结果带来源；
- 详情页选机器那块显示该机器的来源分布；
- 同一来源绑 6 个项目照样成功（没有 409、没有拦截、没有自动解绑）。
"""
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

KEY = "correct-token"

MD_IDS = ["MD-0851", "MD-0852", "MD-0853", "MD-0854", "md-0855", "MD-0856"]
OTHER_IDS = ["K1-0001", "K1-0002", "DUND-0002(0001B)-H", "NOPREFIX"]
ALL_IDS = MD_IDS + OTHER_IDS


def _project(pid: str, status: StatusCode = StatusCode.PUBLISHED) -> Project:
    return Project(project_id=pid, project_name=pid, status=status,
                   status_raw=status.value)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpssrc.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project(pid) for pid in ALL_IDS])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": KEY}))


def _machine(env, **kw):
    body = {"provider": "zhanfu", "share_url": "https://panel.example.invalid/remote/63",
            "password": "PW", "external_no": "63"}
    body.update(kw)
    return env.machines.create(**body)["machine_id"]


def _dist(env, machine_id):
    rows = env.http.get("/api/vps/machines").json()["machines"]
    return next(m for m in rows if m["machine_id"] == machine_id)["source_dist"]


# ---------- 列表 ----------

def test_list_shows_distribution_with_levels_and_top(env):
    mid = _machine(env)
    for pid in MD_IDS + ["K1-0001", "K1-0002", "DUND-0002(0001B)-H", "NOPREFIX"]:
        env.machines.bind(mid, pid)
    dist = {d["source"]: d for d in _dist(env, mid)}
    assert (dist["MD"]["count"], dist["MD"]["level"]) == (6, "danger")
    assert dist["MD"]["top"] is True and dist["MD"]["level_text"]
    assert (dist["K1"]["count"], dist["K1"]["level"]) == (2, "ok")
    assert (dist["DUND"]["count"], dist["DUND"]["level"]) == (1, "ok")
    assert (dist["无前缀"]["count"], dist["无前缀"]["level"]) == (1, "ok")


def test_warn_level_between_three_and_five(env):
    mid = _machine(env)
    for pid in MD_IDS[:3]:
        env.machines.bind(mid, pid)
    assert _dist(env, mid)[0]["level"] == "warn"


def test_machine_without_projects_has_empty_distribution(env):
    mid = _machine(env)
    assert _dist(env, mid) == []


# ---------- 选择器提示 ----------

def test_preview_matches_list_rule(env):
    data = env.http.post("/api/vps/sources/preview",
                         json={"project_ids": MD_IDS + ["K1-0001"]}).json()
    assert data["sources"]["md-0855"] == "MD"
    assert data["sources"]["K1-0001"] == "K1"
    dist = {d["source"]: d for d in data["distribution"]}
    assert (dist["MD"]["count"], dist["MD"]["level"], dist["MD"]["top"]) == (6, "danger", True)
    assert (dist["K1"]["count"], dist["K1"]["level"]) == (1, "ok")


def test_preview_dedupes_and_accepts_empty(env):
    assert env.http.post("/api/vps/sources/preview",
                         json={"project_ids": ["MD-0851", "MD-0851"]}).json()["distribution"][0]["count"] == 1
    assert env.http.post("/api/vps/sources/preview", json={"project_ids": []}).json()["distribution"] == []


def test_search_items_carry_source(env):
    # 候选只列「等待提审」且未绑机器的项目：这里把项目换成等待提审再验证来源字段。
    env.cache.replace([_project(pid, StatusCode.WAITING_SUBMIT) for pid in ALL_IDS])
    items = env.http.get("/api/vps/projects/search", params={"q": "dund"}).json()["items"]
    assert items and items[0]["source"] == "DUND"


# ---------- 只提示、不拦 ----------

def test_six_same_source_projects_bind_without_blocking(env):
    mid = _machine(env)
    response = env.http.put(f"/api/vps/machines/{mid}/projects",
                            json={"project_ids": MD_IDS, "rebind": False})
    assert response.status_code == 200
    assert sorted(env.machines.projects_of(mid)) == sorted(MD_IDS)
    assert _dist(env, mid)[0]["level"] == "danger"


def test_bind_endpoint_never_asks_for_confirmation_on_source(env):
    mid = _machine(env)
    for pid in MD_IDS:
        assert env.http.post(f"/api/vps/machines/{mid}/bind",
                             json={"project_id": pid, "rebind": False}).status_code == 200
    assert len(env.machines.projects_of(mid)) == 6


def test_create_machine_with_crowded_source_succeeds(env):
    response = env.http.post("/api/vps/machines", json={
        "provider": "zhanfu", "share_url": "https://panel.example.invalid/remote/9",
        "password": "PW", "project_ids": MD_IDS, "rebind": False,
    })
    assert response.status_code == 201
    assert response.json()["source_dist"][0]["level"] == "danger"


# ---------- 页面 ----------

def test_vps_page_documents_the_rule(env):
    text = env.http.get("/vps").text
    assert "客户来源分布" in text
    assert "≤2 绿" in text and "3~5 黄" in text and ">5 红" in text
    assert "不拦绑定" in text


def test_detail_page_hints_distribution_of_selected_machine(env):
    mid = _machine(env)
    for pid in MD_IDS:
        env.machines.bind(mid, pid)
    env.machines.bind(mid, "K1-0001")
    text = env.http.get("/project/K1-0001").text
    assert "这台机器的客户来源分布" in text
    assert "MD×6" in text and "vps-chip--src-danger" in text
    assert "K1×1" in text


def test_detail_page_hides_hint_for_unbound_machine(env):
    _machine(env)
    text = env.http.get("/project/MD-0851").text
    assert "这台机器的客户来源分布" in text          # 提示块在页面里
    assert 'data-src-hint="VPS-001" hidden' in text  # 但未绑的机器是隐藏的
