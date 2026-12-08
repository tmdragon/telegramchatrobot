"""提审任务进度视图（src/web/review_progress.py）的单测。

纯函数：把步骤状态翻译成「进行到哪一步 / 哪些完成 / 哪些等人工」。
"""
from datetime import datetime, timezone
from types import SimpleNamespace

from src.web.review_progress import (
    HUMAN_STEP_KEYS,
    STEP_LABELS,
    STEP_STATE,
    TASK_STATUS_LABELS,
    build_progress,
    step_view,
)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)


def _step(key, status, seq, *, error=None, attempt=1):
    return SimpleNamespace(step_key=key, status=status, seq=seq, error=error,
                           attempt=attempt, step_id=f"{key}-{seq}")


def _task(status="running", error=None):
    return SimpleNamespace(task_id="t-1", project_id="PRJ-1", status=status, error=error,
                           created_at=NOW, updated_at=NOW)


def test_step_labels_cover_every_step_key():
    from src.review.steps import STEP_KEYS

    assert set(STEP_LABELS) == set(STEP_KEYS)
    # 上传与提交审核永远标成人工步骤。
    assert HUMAN_STEP_KEYS == {"upload_to_play_console", "submit_for_review"}


def test_step_view_maps_status_to_state():
    assert step_view(_step("resolve_inputs", "succeeded", 1))["state"] == "done"
    assert step_view(_step("open_remote_desktop", "running", 3))["state"] == "active"
    assert step_view(_step("upload_to_play_console", "blocked_human", 6))["state"] == "human"
    assert step_view(_step("build_aab", "awaiting_build", 2))["state"] == "waiting"
    assert step_view(_step("verify_sha256", "failed", 5))["state"] == "failed"
    assert step_view(_step("build_aab", "skipped", 2))["state"] == "skipped"
    assert step_view(_step("submit_for_review", "pending", 7))["state"] == "pending"
    # 未知状态按待执行兜底，不至于把页面搞崩。
    assert step_view(_step("submit_for_review", "???", 7))["state"] == "pending"


def test_manual_steps_are_flagged():
    assert step_view(_step("upload_to_play_console", "pending", 6))["manual"] is True
    assert step_view(_step("download_aab_on_vps", "pending", 4))["manual"] is False


def test_progress_counts_and_headline_when_running():
    steps = [
        _step("resolve_inputs", "succeeded", 1),
        _step("build_aab", "skipped", 2),
        _step("open_remote_desktop", "succeeded", 3),
        _step("download_aab_on_vps", "running", 4),
        _step("verify_sha256", "pending", 5),
        _step("upload_to_play_console", "pending", 6),
        _step("submit_for_review", "pending", 7),
    ]
    item = build_progress(_task("running"), steps)

    assert item["total"] == 7
    assert item["done"] == 2
    assert item["human"] == 0
    assert item["current"]["key"] == "download_aab_on_vps"
    assert "第 4 步" in item["headline"] and "下载 AAB" in item["headline"]
    assert "进行中" in item["headline"]
    assert item["status_label"] == "执行中"


def test_progress_headline_when_waiting_for_human():
    steps = [
        _step("resolve_inputs", "succeeded", 1),
        _step("build_aab", "skipped", 2),
        _step("open_remote_desktop", "succeeded", 3),
        _step("download_aab_on_vps", "succeeded", 4),
        _step("verify_sha256", "succeeded", 5),
        _step("upload_to_play_console", "blocked_human", 6),
        _step("submit_for_review", "pending", 7),
    ]
    item = build_progress(_task("waiting_human"), steps)

    assert item["done"] == 4
    assert item["human"] == 1
    assert "等人工" in item["headline"]
    assert "上传 Play Console" in item["headline"]
    assert item["status_label"] == "等待人工"


def test_progress_headline_when_failed():
    steps = [
        _step("resolve_inputs", "succeeded", 1),
        _step("build_aab", "skipped", 2),
        _step("open_remote_desktop", "succeeded", 3),
        _step("download_aab_on_vps", "failed", 4, error="下载结果回执超时"),
    ]
    item = build_progress(_task("failed", error="下载结果回执超时"), steps)

    assert item["failed"] == 1
    assert "第 4 步" in item["headline"] and "失败" in item["headline"]
    assert item["current"]["error"] == "下载结果回执超时"


def test_progress_without_steps_is_queued():
    item = build_progress(_task("waiting_human"), [])
    assert item["total"] == 0
    assert item["current"] is None
    assert "排队" in item["headline"]


def test_steps_are_sorted_by_seq():
    steps = [
        _step("submit_for_review", "pending", 7),
        _step("resolve_inputs", "succeeded", 1),
    ]
    item = build_progress(_task("running"), steps)
    assert [s["key"] for s in item["steps"]] == ["resolve_inputs", "submit_for_review"]


def test_every_task_status_has_a_label():
    from src.models.review import REVIEW_TASK_STATUSES

    assert set(TASK_STATUS_LABELS) == set(REVIEW_TASK_STATUSES)


def test_step_state_table_covers_every_step_status():
    from src.models.review import REVIEW_STEP_STATUSES

    assert set(STEP_STATE) == set(REVIEW_STEP_STATUSES)
