"""失败任务「彻底删除」：接口 + 库 + 页面入口。

口径（用户 2026-12-13 拍板）：
- 只允许删已经失败（failed）的任务；在跑的、等待人工的一律 409。
- 彻底删除：任务、步骤、重试记录都从库里删掉，不可恢复；只留一条审计。
- 只动这条任务自己的记录：项目、机器绑定、表格、Telegram 都不动。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.review import ReviewApproval, ReviewStep, ReviewTask
from src.store.db import Store
from src.web.app import create_app

KEY = "test-key"
NOT_FAILED = [
    "running", "waiting_human", "preparing", "awaiting_build",
    "awaiting_approval", "completed", "cancelled",
]


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = KEY
    app = create_app(cfg, store, MagicMock(), MagicMock())
    return SimpleNamespace(app=app, store=store,
                           http=TestClient(app, headers={"X-Review-API-Key": KEY}))


def _task(env, task_id: str, status: str, project_id: str = "PRJ-1") -> ReviewTask:
    now = datetime.now(timezone.utc)
    task = ReviewTask(task_id, project_id, "VPS-001", status, "web", now, now)
    env.store.create_review_task(task)
    return task


def _steps(env, task_id: str, count: int = 2) -> None:
    now = datetime.now(timezone.utc)
    for seq in range(1, count + 1):
        env.store.create_review_step(ReviewStep(
            f"{task_id}-s{seq}", task_id, f"step{seq}", seq, "failed", updated_at=now,
        ))


def _approval(env, task_id: str) -> None:
    env.store.create_review_approval(ReviewApproval(
        f"{task_id}-a1", task_id, "step1", "upload", "play", "hash",
        datetime.now(timezone.utc), "tester",
    ))


def _delete(env, task_id: str):
    return env.http.post(f"/api/review/tasks/{task_id}/delete")


# ---------- 成功路径 ----------

def test_delete_failed_task_removes_task_steps_approvals_and_retry(env):
    _task(env, "t-failed", "failed")
    _steps(env, "t-failed", 3)
    _approval(env, "t-failed")
    retries = env.app.state.review_retry_store
    retries.request("t-failed", "tester")

    response = _delete(env, "t-failed")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True and body["task_id"] == "t-failed"
    assert body["project_id"] == "PRJ-1"
    assert body["removed"] == {"steps": 3, "approvals": 1}
    assert env.store.get_review_task("t-failed") is None
    assert env.store.list_review_steps("t-failed") == []
    assert env.store.list_review_approvals("t-failed") == []
    assert retries.get("t-failed") is None


def test_delete_writes_one_audit_row_without_sensitive_values(env):
    _task(env, "t-failed", "failed")

    _delete(env, "t-failed")

    audit = env.store.list_review_audit("t-failed")
    assert [entry.action for entry in audit] == ["review_task_deleted"]
    entry = audit[0]
    assert entry.actor  # 谁删的
    assert entry.at is not None
    assert entry.after == "project=PRJ-1"
    # 审计里不记链接 / 密码之类的敏感值。
    assert "password" not in (entry.before or "").lower()


def test_delete_only_touches_this_task(env):
    _task(env, "t-failed", "failed")
    _task(env, "t-other", "failed")
    _steps(env, "t-other")
    machines = env.app.state.vps_machine_store
    machine = machines.create(
        provider="kuniao", share_url="https://host.invalid/i/remote/1?type=share&key=K",
        password="PW", external_no="1",
    )
    machines.bind(machine["machine_id"], "PRJ-1")

    _delete(env, "t-failed")

    assert env.store.get_review_task("t-other") is not None
    assert len(env.store.list_review_steps("t-other")) == 2
    # 机器绑定不动。
    assert machines.projects_of(machine["machine_id"]) == ["PRJ-1"]


def test_deleting_twice_second_call_is_404(env):
    _task(env, "t-failed", "failed")
    assert _delete(env, "t-failed").status_code == 200
    assert _delete(env, "t-failed").status_code == 404


# ---------- 拒绝路径 ----------

@pytest.mark.parametrize("status", NOT_FAILED)
def test_delete_rejects_everything_but_failed(env, status):
    _task(env, "t-1", status)
    _steps(env, "t-1")

    response = _delete(env, "t-1")

    assert response.status_code == 409
    assert "失败" in response.json()["detail"]
    # 什么都没删。
    assert env.store.get_review_task("t-1") is not None
    assert len(env.store.list_review_steps("t-1")) == 2


def test_delete_unknown_task_is_404(env):
    assert _delete(env, "nope").status_code == 404


def test_delete_requires_review_auth(env):
    _task(env, "t-failed", "failed")
    client = TestClient(env.app)  # 不带 key、不带会话
    assert client.post("/api/review/tasks/t-failed/delete").status_code == 401
    assert env.store.get_review_task("t-failed") is not None


# ---------- 页面入口 ----------

def test_page_offers_delete_only_on_failed_tasks(env):
    _task(env, "t-failed", "failed")
    _task(env, "t-running", "running")
    _task(env, "t-waiting", "waiting_human")

    text = env.http.get("/review").text

    assert 'data-delete-task="t-failed"' in text
    assert 'data-delete-project="PRJ-1"' in text
    assert 'data-delete-task="t-running"' not in text
    assert 'data-delete-task="t-waiting"' not in text


def test_page_confirm_dialog_states_task_project_and_irreversible(env):
    text = env.http.get("/review").text
    assert 'id="delete-task-modal"' in text
    assert "data-delete-task-id" in text
    assert "data-delete-task-project" in text
    assert "删了找不回" in text


def test_delete_js_posts_then_refreshes_task_areas_without_full_reload():
    """删完只重画任务区域，不整页重载（其它页签填了一半的表单、滚动位置不能丢）。"""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[2] / "src" / "web" / "static" / "js"
          / "review-task-delete.js").read_text(encoding="utf-8")
    assert "/api/review/tasks/${encodeURIComponent(taskId)}/delete" in js
    assert "setError(error.message)" in js
    # 不再整页重载。
    assert "window.location.reload()" not in js
    assert "location.reload()" not in js
    # 只换掉那三块服务端渲染的任务区域。
    for area in ("review-progress", "review-recent", "review-details"):
        assert area in js
    assert "replaceWith" in js
    # 新画出来的「重试」按钮要重新绑一次。
    assert "cgr:review-refreshed" in js
    # 列表没刷新成功必须明说，不能让人以为没删掉。
    assert "已删除，但列表没刷新成功" in js


def test_page_task_areas_have_ids_for_partial_refresh(env):
    text = env.http.get("/review").text
    for area in ('id="review-progress"', 'id="review-recent"', 'id="review-details"'):
        assert area in text
    # 页面脚本要能重新绑「从失败步骤重试」按钮。
    assert "cgr:review-refreshed" in text
