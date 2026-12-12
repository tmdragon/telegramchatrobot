"""提审工作台「选项目 → 看机器」：接口 + 页面接线。

口径（用户 2026-12-13 拍板）：
- 选中项目后立刻查有没有绑机器；**只拦两种**：一个机器都没绑、绑的机器全部已停用。
- 绑了多台可用机器 / 分享链接已过期 / 机器信息没查到（检查请求失败）一律**只提示、不拦创建**。
- 已绑机器要显示：系统编号 / 来源 / 访问链接 / 密码是否已填（打码）/ 链接是否过期 /
  空闲还是忙碌（忙碌列出占用它的项目）。忙碌只提示，不拦创建。
- 机器信息要能自动刷新；切换或清空项目时不能残留上一个项目的机器。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.review import ReviewTask
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app

KEY = "test-key"


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = KEY
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache.replace([
        Project(project_id="PRJ-1", project_name="一号项目", status=StatusCode.WAITING_SUBMIT,
                status_raw="等待提审", status_changed_at=datetime.now(timezone.utc), sheets=[]),
        Project(project_id="PRJ-2", project_name="二号项目", status=StatusCode.SUBMITTING,
                status_raw="提审中", status_changed_at=datetime.now(timezone.utc), sheets=[]),
    ])
    return SimpleNamespace(app=app, store=store, machines=app.state.vps_machine_store,
                           http=TestClient(app, headers={"X-Review-API-Key": KEY}))


def _machine(env, project_id: str, **kw):
    machine = env.machines.create(
        provider=kw.pop("provider", "kuniao"),
        share_url=kw.pop("share_url", "https://host.invalid/i/remote/1?type=share&key=K"),
        password=kw.pop("password", "SECRETPW"),
        external_no=kw.pop("external_no", "KN-1"),
        **kw,
    )
    env.machines.bind(machine["machine_id"], project_id)
    return machine


def _machines(env, project_id: str):
    return env.http.get(f"/api/vps/projects/{project_id}/machines")


# ---------- 接口 ----------

def test_project_without_machine_returns_empty(env):
    body = _machines(env, "PRJ-1").json()
    assert body["project_id"] == "PRJ-1"
    assert body["machines"] == [] and body["count"] == 0


def test_bound_machine_shows_basic_info_without_plaintext_password(env):
    machine = _machine(env, "PRJ-1")

    response = _machines(env, "PRJ-1")

    assert response.status_code == 200
    assert "SECRETPW" not in response.text  # 密码明文不出接口
    view = response.json()["machines"][0]
    assert view["machine_id"] == machine["machine_id"]
    assert view["provider_label"]
    assert view["share_url"].startswith("https://host.invalid/")
    assert view["has_password"] is True
    assert view["password_masked"] and view["password_masked"] != "SECRETPW"
    assert view["expiry"]["state"] == "unknown"
    assert view["occupied"] is False


def test_expired_link_is_flagged(env):
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    _machine(env, "PRJ-1", expires_at=past)
    view = _machines(env, "PRJ-1").json()["machines"][0]
    assert view["expiry"]["state"] == "expired"


def test_busy_machine_lists_occupying_projects(env):
    _machine(env, "PRJ-2")
    view = _machines(env, "PRJ-2").json()["machines"][0]
    assert view["occupied"] is True
    assert view["occupying_projects"] == ["PRJ-2"]
    assert "提审中" in view["occupying_reasons"]["PRJ-2"]


def test_running_task_makes_machine_busy(env):
    _machine(env, "PRJ-1")
    now = datetime.now(timezone.utc)
    env.store.create_review_task(ReviewTask("t-1", "PRJ-1", "VPS-001", "running", "web", now, now))
    view = _machines(env, "PRJ-1").json()["machines"][0]
    assert view["occupied"] is True
    assert view["occupying_reasons"]["PRJ-1"] == "提审任务正在跑"


def test_unbinding_removes_machine_from_the_project(env):
    machine = _machine(env, "PRJ-1")
    env.machines.unbind(machine["machine_id"], "PRJ-1")
    assert _machines(env, "PRJ-1").json()["count"] == 0


def test_endpoint_requires_review_auth(env):
    _machine(env, "PRJ-1")
    assert TestClient(env.app).get("/api/vps/projects/PRJ-1/machines").status_code == 401


# ---------- 页面接线 ----------

def test_page_ships_machine_panel_and_create_guard(env):
    text = env.http.get("/review").text
    assert "data-machine-panel" in text
    assert "data-machine-state" in text
    assert "data-machine-body" in text
    assert 'id="task-submit"' in text
    # 没确认机器可用之前，提交也要拦住（按钮置灰之外的第二道保险）。
    assert "还不能创建任务" in text


def test_picker_announces_selection_and_clears_it(env):
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "src" / "web" / "static" / "js"
          / "review-project-picker.js").read_text(encoding="utf-8")
    assert "cgr:review-project-change" in js
    assert "notify(item.id)" in js
    # 手改/清空输入框 = 没有选中项目：select 也要清掉并通知外面。
    assert "select.selectedIndex = -1" in js
    assert 'notify("")' in js


def test_panel_polls_only_while_visible_and_clears_on_switch():
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "src" / "web" / "static" / "js"
          / "review-machine-panel.js").read_text(encoding="utf-8")
    # 轮询只在「选了项目 + 页签当前 + 页面可见 + 顶部自动刷新没关」时跑。
    assert "setInterval(load, POLL_MS)" in js
    assert "document.hidden" in js and "tabActive" in js and "_isAutoOn()" in js
    assert "cgr:tab-active" in js
    # 换项目/清空：作废在途请求并清空面板。
    assert "token += 1" in js
    assert 'bodyEl.textContent = ""' in js
    # 忙碌只提示。
    assert '"blocked"' in js and '"ok"' in js


def test_panel_blocks_only_no_machine_and_all_disabled():
    """只拦两种；机器多了 / 链接过期 / 机器信息没查到都只提示，按钮照常可点。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    js = (root / "src" / "web" / "static" / "js"
          / "review-machine-panel.js").read_text(encoding="utf-8")
    # 两处拦截：没绑机器、绑的机器全部停用。
    assert js.count('setState("blocked"') == 2
    # 三处只提示：多台可用机器、链接已过期、请求失败。
    assert js.count('setState("warn"') == 3
    assert 'setState("error"' not in js
    # 按钮置灰只看 ALLOWED（ok + warn 可点）。
    assert "submit.disabled = !ALLOWED.has(state)" in js
    assert '"warn"' in js

    page = (root / "src" / "web" / "templates" / "review_workflow.html").read_text(encoding="utf-8")
    # 提交时的第二道拦截同样放行 warn。
    assert "machineState !== 'ok' && machineState !== 'warn'" in page
