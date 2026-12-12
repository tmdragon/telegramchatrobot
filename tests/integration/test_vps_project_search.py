"""项目编号搜索建议接口 + 「列表编辑后项目详情自动同步」。

- 搜索：模糊匹配（不区分大小写、支持中间字符）、按编号排序、上限 20（最多 50）、
  只返回真实存在的项目；数据来源与占用判定同一份（app.state.cache）。
- 候选规则（机器是给提审用的）：只有「等待提审」且未绑机器的项目进候选；
  已绑机器的默认不出现，敲完整编号才作为改绑兜底返回并排在最后；其它状态一律选不了。
- 同步：在机器列表接口里改绑定后，项目详情页的 VPS 机器面板必须跟着变。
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


def _project(pid: str, status: StatusCode | None = None, name: str = "") -> Project:
    return Project(project_id=pid, project_name=name or pid, status=status,
                   status_raw=status.value if status else None)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpssearch.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([
        _project("MD-0853", StatusCode.WAITING_SUBMIT, "Junglee Rummy Vip"),
        _project("MD-0851", StatusCode.WAITING_SUBMIT, "Junglee Rummy"),
        _project("K1-242", StatusCode.WAITING_SUBMIT, "Rummy Quest"),
        _project("AA-001", StatusCode.MAKING, "Cellestial Battle"),
        _project("BB-100", StatusCode.SUBMITTING, "提审中项目"),
        _project("ZZ-999", StatusCode.OFF_SHELF, "Old One"),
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


def _create(env, project_ids=None, share="https://m.invalid/rdp"):
    body = {"provider": "kuniao", "share_url": share, "password": "PW"}
    if project_ids is not None:
        body["project_ids"] = project_ids
    return env.http.post("/api/vps/machines", json=body).json()["machine_id"]


def _search(env, q, **params):
    return env.http.get("/api/vps/projects/search", params={"q": q, **params}).json()


# ---------- 搜索接口 ----------

def test_search_matches_case_insensitive_substring(env):
    response = env.http.get("/api/vps/projects/search", params={"q": "md-08"})
    assert response.status_code == 200
    ids = [it["project_id"] for it in response.json()["items"]]
    assert ids == ["MD-0851", "MD-0853"]          # 不区分大小写 + 中间字符匹配 + 按编号排序


def test_search_matches_middle_characters(env):
    ids = [it["project_id"] for it in env.http.get(
        "/api/vps/projects/search", params={"q": "085"}).json()["items"]]
    assert ids == ["MD-0851", "MD-0853"]


def test_search_items_carry_name_and_status(env):
    item = env.http.get("/api/vps/projects/search", params={"q": "MD-0853"}).json()["items"][0]
    assert item["project_id"] == "MD-0853"
    assert item["project_name"] == "Junglee Rummy Vip"
    assert item["status_label"] == "等待提审"
    assert item["status"] == "WAITING_SUBMIT"
    assert item["bound_machine_ids"] == []


def test_search_empty_query_returns_nothing(env):
    body = env.http.get("/api/vps/projects/search", params={"q": "  "}).json()
    assert body["items"] == [] and body["total"] == 0


def test_search_unknown_query_returns_nothing(env):
    body = env.http.get("/api/vps/projects/search", params={"q": "NOPE-999"}).json()
    assert body["items"] == [] and body["total"] == 0 and body["blocked"] == []


def test_search_limit_default_20_and_cap_50(env):
    many = [_project(f"QQ-{i:03d}", StatusCode.WAITING_SUBMIT) for i in range(60)]
    env.cache.replace(many)
    default = env.http.get("/api/vps/projects/search", params={"q": "QQ-"}).json()
    assert len(default["items"]) == 20 and default["total"] == 60 and default["limit"] == 20
    # 排序：按编号升序
    assert [it["project_id"] for it in default["items"]] == [f"QQ-{i:03d}" for i in range(20)]
    capped = env.http.get("/api/vps/projects/search", params={"q": "QQ-", "limit": 999}).json()
    assert len(capped["items"]) == 50 and capped["limit"] == 50


def test_search_only_returns_real_projects(env):
    for item in env.http.get("/api/vps/projects/search", params={"q": "0"}).json()["items"]:
        assert env.cache.get(item["project_id"]) is not None


def test_search_requires_identity(env):
    assert TestClient(env.app).get("/api/vps/projects/search", params={"q": "MD"}).status_code == 401


# ---------- 候选规则：只列「等待提审」且未绑机器 ----------

def test_only_waiting_submit_projects_are_offered(env):
    body = _search(env, "0")   # 命中 MD-0851 / MD-0853 / AA-001 / BB-100
    offered = {it["project_id"] for it in body["items"]}
    assert offered == {"MD-0851", "MD-0853"}
    assert all(it["status"] == "WAITING_SUBMIT" for it in body["items"])


def test_other_status_projects_are_blocked_with_reason(env):
    blocked = {it["project_id"]: it for it in _search(env, "0")["blocked"]}
    assert blocked["AA-001"]["reason"] == "status"          # 我方制作中
    assert blocked["BB-100"]["reason"] == "status"          # 提审中
    assert "AA-001" not in {it["project_id"] for it in _search(env, "0")["items"]}


def test_non_waiting_submit_never_selectable_even_with_exact_id(env):
    body = _search(env, "AA-001")
    assert body["items"] == []
    assert body["blocked"][0]["project_id"] == "AA-001"
    assert body["blocked"][0]["reason"] == "status"


def test_bound_project_hidden_by_default(env):
    mid = _create(env, ["MD-0853"])
    body = _search(env, "md-08")
    assert [it["project_id"] for it in body["items"]] == ["MD-0851"]
    blocked = {it["project_id"]: it for it in body["blocked"]}
    assert blocked["MD-0853"]["reason"] == "bound"
    assert blocked["MD-0853"]["bound_machine_ids"] == [mid]


def test_exact_id_still_finds_bound_project_and_sorts_it_last(env):
    mid = _create(env, ["MD-0853"])
    body = _search(env, "MD-0853")
    item = body["items"][-1]
    assert item["project_id"] == "MD-0853"
    assert item["rebind"] is True
    assert item["bound_machine_ids"] == [mid]

    # 只敲一部分：不出现（默认不列已绑机器的项目）。
    partial = _search(env, "MD-085")
    assert [it["project_id"] for it in partial["items"]] == ["MD-0851"]
    assert {it["project_id"]: it["reason"] for it in partial["blocked"]}["MD-0853"] == "bound"

    # 关键字同时命中未绑和已绑项目时：已绑的兜底候选排在最后。
    env.cache.replace([
        _project("MD-0853", StatusCode.WAITING_SUBMIT, "Junglee Rummy Vip"),
        _project("ZZ-MD-0853", StatusCode.WAITING_SUBMIT, "另一个未绑项目"),
    ])
    both = _search(env, "MD-0853")
    assert [it["project_id"] for it in both["items"]] == ["ZZ-MD-0853", "MD-0853"]
    assert both["items"][0].get("rebind") is not True
    assert both["items"][-1]["rebind"] is True


def test_bound_project_still_needs_explicit_rebind(env):
    """下拉里能搜到已绑项目 ≠ 直接改绑：保存仍走 409 → 确认 → rebind。"""
    first = _create(env, ["MD-0853"])
    second = _create(env, [], share="https://second.invalid/rdp")
    conflict = env.http.put(f"/api/vps/machines/{second}/projects",
                            json={"project_ids": ["MD-0853"]})
    assert conflict.status_code == 409
    assert env.machines.projects_of(first) == ["MD-0853"]


# ---------- 粘贴完整编号仍然校验 ----------

def test_typed_full_id_still_validated_on_save(env):
    mid = _create(env, [])
    response = env.http.put(f"/api/vps/machines/{mid}/projects",
                            json={"project_ids": ["MD-0853", "NOPE-1"]})
    assert response.status_code == 400
    assert response.json()["detail"]["unknown_projects"] == ["NOPE-1"]
    assert env.machines.projects_of(mid) == []


def test_conflict_rebind_flow_unchanged(env):
    first = _create(env, ["MD-0853"])
    second = _create(env, [], share="https://second.invalid/rdp")
    conflict = env.http.put(f"/api/vps/machines/{second}/projects",
                            json={"project_ids": ["MD-0853"]})
    assert conflict.status_code == 409
    assert env.machines.projects_of(first) == ["MD-0853"]
    ok = env.http.put(f"/api/vps/machines/{second}/projects",
                      json={"project_ids": ["MD-0853"], "rebind": True})
    assert ok.status_code == 200
    assert env.machines.projects_of(second) == ["MD-0853"]
    assert env.machines.projects_of(first) == []


# ---------- 列表编辑后，项目详情自动同步 ----------

def _detail_selected(env, project_id: str) -> list[str]:
    """项目详情页的 VPS 机器面板里，当前选中的机器编号。"""
    text = env.http.get(f"/project/{project_id}").text
    import re

    return re.findall(r'<option value="(VPS-\d+)"[^>]*selected', text)


def test_detail_page_follows_bindings_edited_in_machine_list(env):
    first = _create(env, ["MD-0853"])
    second = _create(env, [], share="https://second.invalid/rdp")

    # 绑定后：详情页选中的就是这台机器。
    assert _detail_selected(env, "MD-0853") == [first]

    # 在列表里改绑到另一台（显式确认改绑）→ 详情页跟着变。
    assert env.http.put(f"/api/vps/machines/{second}/projects",
                        json={"project_ids": ["MD-0853"], "rebind": True}).status_code == 200
    assert _detail_selected(env, "MD-0853") == [second]

    # 解绑 → 详情页不再选中任何机器。
    assert env.http.put(f"/api/vps/machines/{second}/projects",
                        json={"project_ids": []}).status_code == 200
    assert _detail_selected(env, "MD-0853") == []


def test_detail_page_and_machine_list_agree(env):
    mid = _create(env, ["K1-242"])
    listing = env.http.get("/api/vps/machines").json()["machines"][0]
    assert listing["machine_id"] == mid
    assert listing["projects"] == ["K1-242"]
    assert _detail_selected(env, "K1-242") == [mid]
    # 机器表是唯一来源：详情页的机器编号必须能在机器表里查到。
    assert env.machines.get(mid) is not None


def test_detail_page_dropdown_lists_only_existing_machines(env):
    mid = _create(env, [])
    text = env.http.get("/project/K1-242").text
    assert f'value="{mid}"' in text


# ---------- 页面元素 ----------

def test_page_has_search_picker_not_plain_input(env):
    _create(env, ["MD-0853"])
    text = env.http.get("/vps").text
    assert 'id="vps-projects"' in text
    assert "data-picker-input" in text
    assert "data-picker-list" in text
    assert "data-chips" in text
    assert "输入编号关键字搜索" in text
    assert "一个项目只能绑一台机器" in text
    assert "候选只列「等待提审」且未绑机器的项目" in text
    assert "data-projects-open=" in text
    assert "发给 Agent" not in text
    assert "交由人工处理" not in text
