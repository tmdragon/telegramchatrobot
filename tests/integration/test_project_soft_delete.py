"""项目软删除 / 恢复。

口径（用户 2026-12-13 拍板）：
- 软删除：只在库里打「已删除」标记，Google 表格里的行不动；列表默认不显示，可勾选显示并恢复。
- 任何项目都能删，但必须输入完整项目编号二次确认；有在跑任务 / 已绑机器只提示，不拦。
- 关联记录都保留（映射、提审任务、播报记录、hash 缓存），已绑的机器自动解绑。
- 删除与恢复不发任何 Telegram 消息、不触发状态变更播报，只写审计。
- 已删除项目不出现在：/api/projects（默认）、分配机器下拉、新建提审任务入口、定时任务。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.review import ReviewTask
from src.models.status import StatusCode
from src.store.db import Store
from src.store.vps_machine import VpsMachineStore
from src.web.app import create_app
from src.web.cache import ProjectCache

KEY = "correct-token"


def _project(pid: str, status: StatusCode = StatusCode.WAITING_SUBMIT) -> Project:
    return Project(project_id=pid, project_name=f"项目 {pid}", package_name=f"com.example.{pid.lower()}",
                   status=status, status_raw=status.value,
                   status_changed_at=datetime.now(timezone.utc), sheets=[])


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "softdelete.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project("AA-001"), _project("BB-002"), _project("CC-003")])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": KEY}))


def _delete(env, pid: str, confirm: str | None = None):
    return env.http.post(f"/api/projects/{pid}/delete",
                         json={"confirm_project_id": pid if confirm is None else confirm})


def _ids(response):
    return [p["project_id"] for p in response.json()["projects"]]


# ---------- 库 / 缓存 ----------

def test_store_marks_and_unmarks(env):
    now = datetime.now(timezone.utc)
    env.store.mark_project_deleted("AA-001", now, "tester", "overview")
    assert env.store.is_project_deleted("AA-001")
    assert env.store.list_deleted_project_ids() == {"AA-001"}
    assert env.store.unmark_project_deleted("AA-001") is True
    assert env.store.list_deleted_project_ids() == set()
    assert env.store.unmark_project_deleted("AA-001") is False


def test_cache_hides_deleted_by_default(env):
    env.cache.mark_deleted("AA-001")
    assert env.cache.get("AA-001") is None
    assert env.cache.get("AA-001", include_deleted=True) is not None
    assert [p.project_id for p in env.cache.list_projects()] == ["BB-002", "CC-003"]
    assert [s.project_id for s in env.cache.list_summaries()] == ["BB-002", "CC-003"]
    with_deleted = {s.project_id: s.deleted for s in env.cache.list_summaries(include_deleted=True)}
    assert with_deleted == {"AA-001": True, "BB-002": False, "CC-003": False}


# ---------- 删除 ----------

def test_delete_requires_exact_project_id(env):
    assert _delete(env, "AA-001", confirm="AA-00").status_code == 400
    assert _delete(env, "AA-001", confirm="").status_code == 400
    assert _delete(env, "AA-001", confirm="aa-001").status_code == 400   # 大小写不同也不行
    assert env.store.is_project_deleted("AA-001") is False


def test_delete_unknown_project_404(env):
    assert _delete(env, "NOPE-1").status_code == 404


def test_delete_marks_and_hides_from_list(env):
    assert _delete(env, "AA-001").status_code == 200
    assert env.store.is_project_deleted("AA-001")
    assert _ids(env.http.get("/api/projects")) == ["BB-002", "CC-003"]
    with_deleted = env.http.get("/api/projects", params={"include_deleted": 1}).json()["projects"]
    assert {p["project_id"]: p["deleted"] for p in with_deleted}["AA-001"] is True


def test_delete_twice_is_conflict(env):
    assert _delete(env, "AA-001").status_code == 200
    assert _delete(env, "AA-001").status_code == 409


def test_delete_unbinds_machines_and_keeps_records(env):
    machine = env.machines.create(provider="kuniao", share_url="https://x.invalid/1", password="PW")
    env.machines.bind(machine["machine_id"], "AA-001")
    env.store.save_mapping_snapshot  # 映射 / 任务记录都不清（这里只验证绑定被摘掉）
    body = _delete(env, "AA-001").json()
    assert body["unbound_machines"] == [machine["machine_id"]]
    assert env.machines.projects_of(machine["machine_id"]) == []
    assert env.machines.machines_of_project("AA-001") == []


def test_delete_info_warns_but_does_not_block(env):
    machine = env.machines.create(provider="kuniao", share_url="https://x.invalid/2", password="PW")
    env.machines.bind(machine["machine_id"], "AA-001")
    now = datetime.now(timezone.utc)
    env.store.create_review_task(ReviewTask(str(uuid4()), "AA-001", machine["machine_id"],
                                            "running", "test", now, now))
    info = env.http.get("/api/projects/AA-001/delete-info").json()
    assert [t["status"] for t in info["in_flight_tasks"]] == ["running"]
    assert info["bound_machines"] == [machine["machine_id"]]
    # 只提示不拦：照样能删
    assert _delete(env, "AA-001").status_code == 200


def test_delete_writes_audit_without_sensitive_values(env):
    assert _delete(env, "AA-001").status_code == 200
    entries = env.store.list_review_audit("project:AA-001")
    assert [e.action for e in entries] == ["project_deleted"]
    assert entries[0].after == "source=overview"


# ---------- 恢复 ----------

def test_restore_makes_project_visible_again(env):
    _delete(env, "AA-001")
    assert env.http.post("/api/projects/AA-001/restore").status_code == 200
    assert _ids(env.http.get("/api/projects")) == ["AA-001", "BB-002", "CC-003"]
    assert env.store.is_project_deleted("AA-001") is False
    actions = [e.action for e in env.store.list_review_audit("project:AA-001")]
    assert actions == ["project_deleted", "project_restored"]


def test_restore_without_delete_is_conflict(env):
    assert env.http.post("/api/projects/AA-001/restore").status_code == 409


# ---------- 已删除项目不出现在其它入口 ----------

def test_deleted_project_not_in_vps_picker(env):
    _delete(env, "AA-001")
    items = env.http.get("/api/vps/projects/search", params={"q": "AA"}).json()["items"]
    assert items == []
    # 连绑定接口也拦：已删除项目在机器表看来「不存在」
    machine = env.machines.create(provider="kuniao", share_url="https://x.invalid/3", password="PW")
    response = env.http.put(f"/api/vps/machines/{machine['machine_id']}/projects",
                            json={"project_ids": ["AA-001"]})
    assert response.status_code == 400
    assert response.json()["detail"]["unknown_projects"] == ["AA-001"]


def test_deleted_project_cannot_start_review_task(env):
    _delete(env, "AA-001")
    from src.web.review_workflow import ReviewWorkflow, ReviewWorkflowError

    workflow = ReviewWorkflow(env.store, env.cache, machines=env.machines)
    with pytest.raises(ReviewWorkflowError) as exc:
        workflow.start_task("AA-001", "test")
    assert exc.value.status_code == 404


def test_deleted_project_detail_page_is_404(env):
    _delete(env, "AA-001")
    assert env.http.get("/project/AA-001").status_code == 404


# ---------- 刷新不会把已删除项目放回来 ----------

def test_refresh_keeps_deleted_hidden_and_skips_broadcast(env):
    from src.web.refresher import BackgroundRefresher

    class _Repo:
        def fetch_all(self, spreadsheets):
            return [_project("AA-001"), _project("BB-002"), _project("CC-003")]

    class _Mappings:
        def load_all(self):
            return []

    _delete(env, "AA-001")
    refresher = BackgroundRefresher(_Repo(), _Mappings(), env.store, MagicMock(), env.cache)
    import asyncio

    result = asyncio.run(refresher.refresh_now())
    assert [p.project_id for p in result["changes"]] == []
    assert env.cache.get("AA-001") is None
    assert [p.project_id for p in env.cache.list_projects()] == ["BB-002", "CC-003"]


# ---------- 播报侧：已删除项目一律不播报 ----------

def _broadcast_svc(cache, sent):
    from src.bot.broadcast import BroadcastSvc
    from src.models.project import Mapping

    class _Bot:
        async def send_message(self, chat_id, text):
            sent.append(str(chat_id))

    class _Mappings:
        def load_all(self):
            return [Mapping(project_id="AA-001", chat_id="-100", note="", enabled=True)]

    class _StoreStub:
        def log_broadcast(self, **kw):
            pass

        def record_status(self, *a, **kw):
            pass

        def save_mapping_snapshot(self, m):
            pass

        def latest_successful_broadcast(self, project_id, chat_id):
            return None

        def find_unbroadcast_projects(self, limit=200):
            return []

    return BroadcastSvc(
        bot_service=_Bot(), mapping_repo=_Mappings(), store=_StoreStub(), cache=cache,
        admin_chat_id=1, admin_broadcast_chats=[], retry_delays=(0.0,),
    )


@pytest.mark.asyncio
async def test_broadcast_skips_deleted_project(env):
    _delete(env, "AA-001")
    sent: list[str] = []
    svc = _broadcast_svc(env.cache, sent)
    result = await svc.broadcast_project(env.cache.get("AA-001", include_deleted=True))
    assert result.get("deleted") is True
    assert result["sent"] == 0
    assert sent == []


@pytest.mark.asyncio
async def test_broadcast_still_sends_for_active_project(env):
    sent: list[str] = []
    svc = _broadcast_svc(env.cache, sent)
    result = await svc.broadcast_project(env.cache.get("AA-001"))
    assert result.get("deleted") is None
    assert result["sent"] >= 1
    assert sent


@pytest.mark.asyncio
async def test_broadcast_is_not_fooled_by_mock_cache(env):
    """缓存对象是 MagicMock 时不能把所有项目都当成已删除（否则整条播报链路被静默跳过）。"""
    sent: list[str] = []
    svc = _broadcast_svc(MagicMock(), sent)
    result = await svc.broadcast_project(_project("AA-001"))
    assert result.get("deleted") is None
    assert sent


# ---------- 总览页面 ----------

def test_overview_renders_deleted_row_hidden_with_restore_button(env):
    _delete(env, "AA-001")
    text = env.http.get("/").text
    assert 'data-project-id="AA-001"' in text
    assert 'data-deleted="1"' in text
    assert 'data-project-restore="AA-001"' in text
    assert "已删除" in text
    # 默认隐藏（服务端就带 display:none）
    row_start = text.index('data-project-id="AA-001"')
    row = text[text.rindex("<tr", 0, row_start):row_start]
    assert "display:none" in row


def test_overview_active_row_has_delete_button(env):
    text = env.http.get("/").text
    assert 'data-project-delete="BB-002"' in text


# ---------- 包名筛选（与编号筛选并排、互不影响） ----------

def test_overview_has_package_filter_next_to_id_filter(env):
    text = env.http.get("/").text
    assert 'id="filter-package"' in text
    assert 'id="filter-id"' in text
    assert 'id="filter-show-deleted"' in text


def test_filter_js_combines_id_package_and_deleted():
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    js = (root / "src" / "web" / "static" / "js" / "overview-filter.js").read_text(encoding="utf-8")
    assert "filter-package" in js and "filter-show-deleted" in js
    # 两个条件是「与」关系：任一不命中就隐藏
    assert "(!q || id.includes(q))" in js
    assert "(!pkgQ || pkg.includes(pkgQ))" in js
    assert "(!isDeleted || showDeleted)" in js


def test_live_js_keeps_deleted_counter_in_sync():
    """表头「（已删除 N 个）」必须跟着动态刷新一起改，否则恢复完还写着旧值。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    js = (root / "src" / "web" / "static" / "js" / "overview-live.js").read_text(encoding="utf-8")
    assert "data-deleted-count" in js
    assert "freshList.filter((p) => p.deleted).length" in js
