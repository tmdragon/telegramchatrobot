"""VPS 管理（第 ① 步）：机器表、链接解析、占用判定、列表接口与页面。

全部用 stub：不碰真实表格、不连 VPS、不发消息。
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
from src.web.vps_occupancy import (
    IDLE_PROJECT_STATUSES,
    OCCUPYING_PROJECT_STATUSES,
    machine_occupancy,
    project_occupies,
)
from src.web.vps_share_link import detect_provider, parse_share_text

KEY = "correct-token"
SHARE = (
    "https://home.kuniaovps.com/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)


def _project(pid: str, status: StatusCode | None) -> Project:
    return Project(project_id=pid, project_name=pid, status=status,
                   status_raw=status.value if status else None)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vps.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([
        _project("PRJ-1", StatusCode.SECOND_REVIEW),
        _project("PRJ-2", StatusCode.PUBLISHED),
        _project("PRJ-3", StatusCode.SUBMITTING),
    ])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(
        app=app, store=store, cache=cache, machines=machines,
        http=TestClient(app, headers={"X-Review-API-Key": KEY}),
    )


# ---------- 机器表 ----------

def test_machine_ids_increment_and_are_not_reused(env):
    a = env.machines.create(provider="kuniao", share_url="https://a.invalid", password="pw")
    b = env.machines.create(provider="zhanfu", share_url="https://b.invalid", password="pw")
    assert (a["machine_id"], b["machine_id"]) == ("VPS-001", "VPS-002")
    env.machines.soft_delete("VPS-001")
    c = env.machines.create(provider="external", share_url="https://c.invalid", password="pw")
    assert c["machine_id"] == "VPS-003"          # 删除的编号不复用
    assert [m["machine_id"] for m in env.machines.list_machines()] == ["VPS-002", "VPS-003"]
    assert len(env.machines.list_machines(include_deleted=True)) == 3


def test_machine_can_bind_multiple_projects(env):
    m = env.machines.create(provider="kuniao", share_url="https://a.invalid", password="pw")
    env.machines.bind(m["machine_id"], "PRJ-1")
    env.machines.bind(m["machine_id"], "PRJ-2")
    env.machines.bind(m["machine_id"], "PRJ-1")   # 重复绑定幂等
    assert env.machines.projects_of(m["machine_id"]) == ["PRJ-1", "PRJ-2"]
    env.machines.unbind(m["machine_id"], "PRJ-1")
    assert env.machines.projects_of(m["machine_id"]) == ["PRJ-2"]
    assert [x["machine_id"] for x in env.machines.machines_of_project("PRJ-2")] == [m["machine_id"]]


# ---------- 链接解析 ----------

def test_parse_share_text_extracts_everything():
    parsed = parse_share_text(SHARE)
    assert parsed["ok"] is True
    assert parsed["share_url"].startswith("https://home.kuniaovps.com/i/remote/35")
    assert parsed["password"] == "SECRETPW"
    assert parsed["provider"] == "kuniao"
    assert parsed["external_no"] == "35"


def test_parse_falls_back_to_url_only():
    parsed = parse_share_text("https://example.invalid/x 随便一段没有标签的文字")
    assert parsed["ok"] is True
    assert parsed["share_url"] == "https://example.invalid/x"
    assert parsed["password"] == ""
    assert parsed["provider"] is None


def test_parse_rejects_empty_and_provider_detection():
    assert parse_share_text("")["ok"] is False
    assert detect_provider("https://home.kuniaovps.com/x") == "kuniao"
    assert detect_provider("https://unknown.invalid/x") is None


# ---------- 占用判定（唯一出处） ----------

def test_occupancy_mapping_covers_all_statuses():
    from src.models.status import StatusCode as S

    assert OCCUPYING_PROJECT_STATUSES | IDLE_PROJECT_STATUSES == {s.value for s in S}
    assert not (OCCUPYING_PROJECT_STATUSES & IDLE_PROJECT_STATUSES)
    # 用户口径：审核中算占用，审核通过（已发布）算空闲。
    assert project_occupies(SimpleNamespace(status=S.SUBMITTING)) is True
    assert project_occupies(SimpleNamespace(status=S.SECOND_REVIEW)) is True
    assert project_occupies(SimpleNamespace(status=S.PUBLISHED)) is False
    assert project_occupies(SimpleNamespace(status=S.OFF_SHELF)) is False
    assert project_occupies(SimpleNamespace(status=None)) is False


def test_machine_occupancy_lists_occupying_projects():
    projects = {
        "PRJ-1": _project("PRJ-1", StatusCode.SECOND_REVIEW),
        "PRJ-2": _project("PRJ-2", StatusCode.PUBLISHED),
    }
    result = machine_occupancy(
        machine_id="VPS-001",
        bindings={"VPS-001": ["PRJ-1", "PRJ-2"]},
        projects_by_id=projects,
        tasks=[],
    )
    assert result["occupied"] is True
    assert result["projects"] == ["PRJ-1"]
    assert "复审中" in result["reasons"]["PRJ-1"]


def test_machine_occupancy_counts_running_task():
    projects = {"PRJ-2": _project("PRJ-2", StatusCode.WAITING_SUBMIT)}
    task = SimpleNamespace(project_id="PRJ-2", status="running")
    result = machine_occupancy(
        machine_id="VPS-001", bindings={"VPS-001": ["PRJ-2"]},
        projects_by_id=projects, tasks=[task],
    )
    assert result["occupied"] is True
    assert result["reasons"]["PRJ-2"] == "提审任务正在跑"


def test_machine_is_idle_when_nothing_in_review():
    projects = {"PRJ-2": _project("PRJ-2", StatusCode.PUBLISHED)}
    result = machine_occupancy(
        machine_id="VPS-001", bindings={"VPS-001": ["PRJ-2"]},
        projects_by_id=projects, tasks=[],
    )
    assert result == {"occupied": False, "projects": [], "reasons": {}}


# ---------- 接口 ----------

def test_create_list_and_mask_password(env):
    created = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://a.invalid/x", "password": "pw",
        "external_no": "35", "note": "备注",
    })
    assert created.status_code == 201
    body = created.json()
    assert body["machine_id"] == "VPS-001"
    assert body["password_masked"] == "••••••"
    assert "pw" not in created.text            # 列表接口不回明文密码
    assert body["share_url"] == "https://a.invalid/x"   # 链接按需求直接显示

    listing = env.http.get("/api/vps/machines").json()["machines"]
    assert len(listing) == 1 and listing[0]["occupied"] is False


def test_create_requires_url_and_password(env):
    assert env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "", "password": "pw"}).status_code == 400
    assert env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://a.invalid", "password": " "}).status_code == 400


def test_bind_shows_occupancy_and_delete_rules(env):
    machine = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://a.invalid", "password": "pw"}).json()
    mid = machine["machine_id"]

    env.http.post(f"/api/vps/machines/{mid}/bind", json={"project_id": "PRJ-1"})
    env.http.post(f"/api/vps/machines/{mid}/bind", json={"project_id": "PRJ-2"})
    listing = env.http.get("/api/vps/machines").json()["machines"][0]
    assert listing["projects"] == ["PRJ-1", "PRJ-2"]
    # PRJ-1 在复审中 → 占用；PRJ-2 已发布 → 不算。
    assert listing["occupied"] is True
    assert listing["occupying_projects"] == ["PRJ-1"]

    # 占用中不允许删除。
    blocked = env.http.delete(f"/api/vps/machines/{mid}")
    assert blocked.status_code == 409
    assert "占用" in blocked.json()["detail"]

    # 解绑占用项目后可以删。
    env.http.post(f"/api/vps/machines/{mid}/unbind", json={"project_id": "PRJ-1"})
    assert env.http.delete(f"/api/vps/machines/{mid}").status_code == 200
    assert env.http.get("/api/vps/machines").json()["machines"] == []
    assert env.http.delete(f"/api/vps/machines/{mid}").status_code == 404


def test_reveal_password_writes_audit(env):
    machine = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://a.invalid", "password": "pw"}).json()
    revealed = env.http.get(f"/api/vps/machines/{machine['machine_id']}/password")
    assert revealed.status_code == 200
    assert revealed.json()["password"] == "pw"
    actions = [e.action for e in env.store.list_review_audit(f"vps:{machine['machine_id']}")]
    assert "vps_password_revealed" in actions


def test_parse_endpoint(env):
    response = env.http.post("/api/vps/machines/parse", json={"text": SHARE})
    assert response.status_code == 200
    assert response.json()["provider"] == "kuniao"


def test_endpoints_require_authentication(env):
    plain = TestClient(env.app)
    assert plain.get("/api/vps/machines").status_code == 401
    assert plain.get("/vps", follow_redirects=False).status_code == 303


# ---------- 页面 ----------

def test_page_renders_and_has_sidebar_entry(env):
    text = env.http.get("/vps").text
    assert "VPS 管理" in text
    assert 'id="vps-create-form"' in text
    assert "发给 Agent" not in text
    assert "交由人工处理" not in text
    sidebar = env.http.get("/review").text
    assert 'href="/vps"' in sidebar


def test_import_from_sheet_creates_and_binds_machines(env):
    from datetime import datetime, timezone

    from src.models.project import Field, Project, SheetView

    cell = (
        "https://home.kuniaovps.com/i/remote/35?type=share&key=K&ipAddress=1.2.3.4\n"
        "访问密码：PW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
    )
    env.cache.replace([Project(
        project_id="PRJ-9", project_name="p",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[Field(name="VPS虚拟机信息", value=cell, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])

    response = env.http.post("/api/vps/machines/import-from-sheet")
    assert response.status_code == 200
    created = response.json()["created"]
    assert created and created[0]["project_id"] == "PRJ-9"
    machine = env.machines.get(created[0]["machine_id"])
    assert machine["provider"] == "kuniao"
    assert machine["external_no"] == "35"
    assert env.machines.projects_of(machine["machine_id"]) == ["PRJ-9"]

    # 再导一次不会重复建。
    again = env.http.post("/api/vps/machines/import-from-sheet").json()
    assert again["created"] == []
    assert "PRJ-9" in again["skipped"]


def test_import_from_sheet_creates_and_binds_machines(env):
    from datetime import datetime, timezone

    from src.models.project import Field, Project, SheetView

    cell = (
        "https://home.kuniaovps.com/i/remote/35?type=share&key=K&ipAddress=1.2.3.4\n"
        "访问密码：PW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
    )
    env.cache.replace([Project(
        project_id="PRJ-9", project_name="p",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[Field(name="VPS虚拟机信息", value=cell, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])

    response = env.http.post("/api/vps/machines/import-from-sheet")
    assert response.status_code == 200
    created = response.json()["created"]
    assert created and created[0]["project_id"] == "PRJ-9"
    machine = env.machines.get(created[0]["machine_id"])
    assert machine["provider"] == "kuniao"
    assert machine["external_no"] == "35"
    assert env.machines.projects_of(machine["machine_id"]) == ["PRJ-9"]

    # 再导一次不会重复建。
    again = env.http.post("/api/vps/machines/import-from-sheet").json()
    assert again["created"] == []
    assert "PRJ-9" in again["skipped"]


def test_import_from_sheet_creates_and_binds_machines(env):
    from datetime import datetime, timezone

    from src.models.project import Field, Project, SheetView

    cell = (
        "https://home.kuniaovps.com/i/remote/35?type=share&key=K&ipAddress=1.2.3.4\n"
        "访问密码：PW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
    )
    env.cache.replace([Project(
        project_id="PRJ-9", project_name="p",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[Field(name="VPS虚拟机信息", value=cell, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])

    response = env.http.post("/api/vps/machines/import-from-sheet")
    assert response.status_code == 200
    created = response.json()["created"]
    assert created and created[0]["project_id"] == "PRJ-9"
    machine = env.machines.get(created[0]["machine_id"])
    assert machine["provider"] == "kuniao"
    assert machine["external_no"] == "35"
    assert env.machines.projects_of(machine["machine_id"]) == ["PRJ-9"]

    # 再导一次不会重复建。
    again = env.http.post("/api/vps/machines/import-from-sheet").json()
    assert again["created"] == []
    assert "PRJ-9" in again["skipped"]
