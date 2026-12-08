"""机器占用判定 —— **唯一出处**。

「占用 / 空闲」只在这个模块里判一次，页面、接口、删除校验都调它，
不要在别处再各判一遍（否则表格一改状态，列表和删除校验就会各说各话）。

判定口径（用户口径：上面有包在审核视为占用，审核通过后视为空闲）：

- **项目状态**在 :data:`OCCUPYING_PROJECT_STATUSES` 里 → 占用（包还在审核链路里）。
- 该机器绑定的项目有**提审任务正在跑**（:data:`IN_FLIGHT_TASK_STATUSES`）→ 占用。
- 其余 → 空闲。

在架监控（商店上架监测 / 在架监控）会直接把项目状态写成「已发布」/「已下架」，
所以它们发现过审、下架之后，这里的占用判定自动跟着变空闲——不需要额外联动代码。
"""
from __future__ import annotations

from typing import Any, Iterable

# 包还在审核链路里的项目状态（一审通过 / 一审打回 都还没走完审核）。
OCCUPYING_PROJECT_STATUSES = frozenset({
    "SUBMITTING",            # 提审中
    "FIRST_REVIEW_PASSED",   # 一审通过（还要过复审）
    "FIRST_REVIEW_REJECTED", # 一审打回（等重提）
    "SECOND_REVIEW",         # 复审中
})

# 这些状态明确**不**占用：包还没提交 / 我们自己在重做 / 审核已过 / 已下架。
IDLE_PROJECT_STATUSES = frozenset({
    "ORDERED", "MAKING", "CLIENT_REVIEW", "REWORK", "WAITING_AAB", "WAITING_SUBMIT",
    "REMAKING", "PUBLISHED", "OFF_SHELF",
})

# 提审任务正在跑（机器正被自动化使用）。
IN_FLIGHT_TASK_STATUSES = frozenset({
    "preparing", "running", "awaiting_build", "awaiting_approval",
})

OCCUPYING_STATUS_LABELS = {
    "SUBMITTING": "提审中",
    "FIRST_REVIEW_PASSED": "一审通过",
    "FIRST_REVIEW_REJECTED": "一审打回",
    "SECOND_REVIEW": "复审中",
}

# 全部 13 个状态的中文名（只用于展示，不参与判定）。
STATUS_LABELS = {
    "ORDERED": "对方下单",
    "MAKING": "我方制作中",
    "CLIENT_REVIEW": "对方验收中",
    "REWORK": "返工中",
    "WAITING_AAB": "等待AAB包",
    "WAITING_SUBMIT": "等待提审",
    "SUBMITTING": "提审中",
    "FIRST_REVIEW_PASSED": "一审通过",
    "FIRST_REVIEW_REJECTED": "一审打回",
    "SECOND_REVIEW": "复审中",
    "REMAKING": "我方重做中",
    "PUBLISHED": "已发布",
    "OFF_SHELF": "已下架",
}


def project_occupies(project: Any) -> bool:
    """这个项目是否有包在审核。"""
    status = getattr(project, "status", None)
    return getattr(status, "value", status) in OCCUPYING_PROJECT_STATUSES


def project_status_label(project: Any) -> str:
    status = getattr(project, "status", None)
    value = getattr(status, "value", status)
    return STATUS_LABELS.get(value, str(value or "—"))


def machine_occupancy(
    *,
    machine_id: str,
    bindings: dict[str, list[str]],
    projects_by_id: dict[str, Any],
    tasks: Iterable[Any],
) -> dict:
    """算一台机器的占用情况。

    Returns: ``{"occupied": bool, "projects": [项目编号…], "reasons": {项目编号: 原因}}``
    """
    bound = bindings.get(machine_id, [])
    reasons: dict[str, str] = {}
    for project_id in bound:
        project = projects_by_id.get(project_id)
        if project is not None and project_occupies(project):
            reasons[project_id] = f"状态：{project_status_label(project)}"
    for task in tasks:
        if getattr(task, "project_id", None) not in bound:
            continue
        if getattr(task, "status", "") in IN_FLIGHT_TASK_STATUSES:
            reasons.setdefault(task.project_id, "提审任务正在跑")
    return {
        "occupied": bool(reasons),
        "projects": sorted(reasons),
        "reasons": reasons,
    }


def project_occupancy_detail(project_id: str, project: Any, tasks: Iterable[Any]) -> dict:
    """单个关联项目的占用明细（规则与 :func:`machine_occupancy` 完全一致）。

    列表里要让人看出「为什么占用 / 为什么空闲」，所以把状态文案和原因一起给出来。
    """
    status_value = getattr(getattr(project, "status", None), "value",
                          getattr(project, "status", None))
    reason = ""
    if project is not None and project_occupies(project):
        reason = f"状态：{project_status_label(project)}"
    else:
        for task in tasks:
            if getattr(task, "project_id", None) == project_id and (
                getattr(task, "status", "") in IN_FLIGHT_TASK_STATUSES
            ):
                reason = "提审任务正在跑"
                break
    return {
        "project_id": project_id,
        "status": status_value or "",
        "status_label": project_status_label(project) if project is not None else "（不在项目列表）",
        "occupied": bool(reason),
        "reason": reason,
    }
