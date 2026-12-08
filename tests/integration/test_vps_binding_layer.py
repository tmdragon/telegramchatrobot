"""机器↔项目的关联存在哪一层：按机器内部编号，不是按链接/密码文本。

用真实数据验证：更新一台已绑定机器的链接后，
- 机器表里的绑定关系、列表里的关联项目与占用情况不变；
- 项目详情页仍然指向这台机器。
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

NEW_SHARE = (
    "https://home.kuniaovps.com/i/remote/77?type=share&key=NEWKEY&ipAddress=1.2.3.4\n"
    "访问密码：NEWPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpsassoc.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([
        Project(project_id="MD-0853", project_name="Junglee Rummy Vip",
                status=StatusCode.SECOND_REVIEW, status_raw="复审中"),
        Project(project_id="K1-242", project_name="Rummy Quest",
                status=StatusCode.PUBLISHED, status_raw="已发布"),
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


def _detail_selected(env, project_id: str) -> list[str]:
    import re

    text = env.http.get(f"/project/{project_id}").text
    return re.findall(r'<option value="(VPS-\d+)"[^>]*selected', text)


def test_binding_is_keyed_by_machine_id_not_by_link(env):
    mid = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://old.invalid/rdp", "password": "OLDPW",
        "project_ids": ["MD-0853", "K1-242"],
    }).json()["machine_id"]

    # 绑定表里只有机器编号 + 项目编号，没有任何链接/密码字段。
    cols = [r[1] for r in env.store._conn().execute("PRAGMA table_info(vps_machine_project)")]
    assert cols == ["machine_id", "project_id", "created_at"]
    rows = list(env.store._conn().execute(
        "SELECT machine_id, project_id FROM vps_machine_project ORDER BY project_id"))
    assert [(r[0], r[1]) for r in rows] == [(mid, "K1-242"), (mid, "MD-0853")]


def test_updating_link_keeps_bindings_occupancy_and_detail(env):
    mid = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://old.invalid/rdp", "password": "OLDPW",
        "project_ids": ["MD-0853", "K1-242"],
    }).json()["machine_id"]

    before = env.http.get("/api/vps/machines").json()["machines"][0]
    assert before["projects"] == ["K1-242", "MD-0853"]
    assert before["occupied"] is True
    assert before["occupying_projects"] == ["MD-0853"]
    assert _detail_selected(env, "MD-0853") == [mid]

    # 更新链接 + 密码 + 有效期（旧值作废）。
    preview = env.http.post(f"/api/vps/machines/{mid}/credentials/preview",
                            json={"text": NEW_SHARE}).json()
    saved = env.http.put(f"/api/vps/machines/{mid}/credentials", json={
        "share_url": preview["share_url"], "password": preview["password"],
        "expires_at": preview["expires_at"],
    })
    assert saved.status_code == 200
    assert set(saved.json()["updated_fields"]) == {"expires_at", "password", "share_url"}

    after = env.http.get("/api/vps/machines").json()["machines"][0]
    # 链接/密码/有效期确实换了
    assert after["share_url"] == preview["share_url"]
    assert after["expires_at"] == preview["expires_at"]
    # 绑定与占用原样保留
    assert after["projects"] == before["projects"]
    assert after["occupied"] is True
    assert after["occupying_projects"] == ["MD-0853"]
    assert [d["project_id"] for d in after["project_details"]] == ["K1-242", "MD-0853"]
    # 项目详情页仍然指向这台机器
    assert _detail_selected(env, "MD-0853") == [mid]
    assert _detail_selected(env, "K1-242") == [mid]
    # 机器内部编号没变
    assert after["machine_id"] == mid


def test_updating_link_does_not_touch_other_machines(env):
    first = env.http.post("/api/vps/machines", json={
        "provider": "kuniao", "share_url": "https://a.invalid", "password": "PWA",
        "project_ids": ["MD-0853"]}).json()["machine_id"]
    second = env.http.post("/api/vps/machines", json={
        "provider": "zhanfu", "share_url": "https://b.invalid", "password": "PWB"}).json()["machine_id"]

    env.http.put(f"/api/vps/machines/{first}/credentials",
                 json={"share_url": "https://a2.invalid", "password": "PWA2"})

    machines = {m["machine_id"]: m for m in env.http.get("/api/vps/machines").json()["machines"]}
    assert machines[second]["share_url"] == "https://b.invalid"
    assert machines[second]["password_masked"] == "••••••"
    assert machines[first]["share_url"] == "https://a2.invalid"
    assert machines[first]["projects"] == ["MD-0853"]
