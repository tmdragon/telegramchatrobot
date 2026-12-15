"""提审任务进度视图：把步骤状态翻译成「当前进行到哪一步、哪些已完成、哪些在等人工」。

页面（``/review``）用它渲染进度卡片；纯函数、不碰数据库，方便单测。

状态语义（步骤级 ``status`` → 展示态）：

- ``succeeded`` → done（已完成）
- ``running`` → active（进行中）
- ``blocked_human`` / ``awaiting_approval`` → human（等人工）
- ``awaiting_build`` → waiting（等对方构建结果）
- ``ready`` / ``pending`` → pending（待执行）
- ``failed`` → failed；``skipped`` / ``cancelled`` → skipped

上传 Play Console 与提交审核**永远是人工步骤**，卡片上单独标出来，
免得看的人以为它们卡住了。
"""
from __future__ import annotations

from typing import Any

STEP_LABELS: dict[str, str] = {
    "resolve_inputs": "解析输入",
    "build_aab": "构建 AAB",
    "open_remote_desktop": "打开远程桌面",
    "download_aab_on_vps": "下载 AAB",
    "verify_sha256": "校验 SHA256",
    "upload_to_play_console": "上传 Play Console",
    "submit_for_review": "提交审核",
}

# 自动化到「校验 SHA256」为止；这两步永远由人在 Play Console 里做。
HUMAN_STEP_KEYS = frozenset({"upload_to_play_console", "submit_for_review"})

TASK_STATUS_LABELS: dict[str, str] = {
    "preparing": "排队中",
    "waiting_human": "等待人工",
    "awaiting_approval": "等待审批",
    "awaiting_build": "等待构建",
    "running": "执行中",
    "completed": "已完成",
    "failed": "失败",
    "cancelled": "已取消",
}

STEP_STATE: dict[str, str] = {
    "succeeded": "done",
    "running": "active",
    "blocked_human": "human",
    "awaiting_approval": "human",
    "awaiting_build": "waiting",
    "ready": "pending",
    "pending": "pending",
    "failed": "failed",
    "skipped": "skipped",
    "cancelled": "skipped",
}

STEP_STATE_LABELS: dict[str, str] = {
    "done": "已完成",
    "active": "进行中",
    "human": "等人工",
    "waiting": "等构建结果",
    "pending": "待执行",
    "failed": "失败",
    "skipped": "已跳过",
}


def step_view(step: Any) -> dict:
    """单个步骤 → 展示用 dict。"""
    state = STEP_STATE.get(getattr(step, "status", ""), "pending")
    key = getattr(step, "step_key", "")
    return {
        "key": key,
        "label": STEP_LABELS.get(key, key),
        "status": getattr(step, "status", ""),
        "state": state,
        "state_label": STEP_STATE_LABELS[state],
        "manual": key in HUMAN_STEP_KEYS,
        "error": getattr(step, "error", None),
        "attempt": getattr(step, "attempt", 0),
        "seq": getattr(step, "seq", 0),
    }


def _headline(views: list[dict], task_status: str) -> str:
    if not views:
        return "排队中：等待后台 worker 领取"
    failed = next((v for v in views if v["state"] == "failed"), None)
    if failed is not None:
        return f"第 {failed['seq']} 步「{failed['label']}」失败"
    current = next(
        (v for v in views if v["state"] in ("active", "waiting", "human")), None
    )
    if current is not None:
        return (
            f"进行到第 {current['seq']} 步「{current['label']}」"
            f"（{current['state_label']}）"
        )
    if all(v["state"] in ("done", "skipped") for v in views):
        return "自动步骤全部完成"
    return "排队中：等待后台 worker 领取" if task_status == "waiting_human" else "等待开始"


def build_progress(task: Any, steps: list[Any]) -> dict:
    """一个任务 → 进度卡片需要的全部数据。"""
    views = [
        step_view(step)
        for step in sorted(steps, key=lambda s: (getattr(s, "seq", 0), getattr(s, "step_id", "")))
    ]
    status = getattr(task, "status", "")
    current = next(
        (v for v in views if v["state"] in ("active", "waiting", "human", "failed")), None
    )
    return {
        "task": task,
        "steps": views,
        "total": len(views),
        "done": sum(1 for v in views if v["state"] == "done"),
        "human": sum(1 for v in views if v["state"] == "human"),
        "failed": sum(1 for v in views if v["state"] == "failed"),
        "current": current,
        "headline": _headline(views, status),
        "status": status,
        "status_label": TASK_STATUS_LABELS.get(status, status),
        "error": getattr(task, "error", None),
    }
