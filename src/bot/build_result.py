"""群指令触发的 AAB 构建：终态消费（成功 → 状态改成「等待提审」并播报）。

口径（用户 2026-12-09 拍板）：

- **成功**（webhook 或轮询确认 ``succeeded``）→ 状态从「等待AAB包」改成「等待提审」，
  并按现有播报规则播报到关联客户群（``note_status_change`` + ``broadcast_pending_changes``：
  成功才出队、失败告警并保留队列）。
- **失败 / 取消 / 对方长时间无结果** → 状态留在「等待AAB包」，**告警管理员群 + 写结构化日志**，
  不自动重试、不改任务数据、**不向客户群发消息**。
- 构建结果两条路：对方 webhook（``/api/review/build-callback/{key}?token=``）优先；
  轮询 ``GET /api/v1/builds/<id>`` 兜底（每轮最多 :data:`MAX_POLLS_PER_RUN` 条）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from src.gp_packer_builds import BUILD_TERMINAL_STATUSES, build_status
from src.gp_packer_errors import GpPackerAuthError, GpPackerError, GpPackerRateLimited
from src.store.bot_build import BotBuild, BotBuildStore
from src.web.status_writer import STATUS_WAITING_SUBMIT, set_project_status

log = logging.getLogger(__name__)

MAX_POLLS_PER_RUN = 3
# 超过这个时长还没终态：告警 + 标记已处置（不自动重试）。
BUILD_TIMEOUT_SECONDS = 1800


def apply_result(store: BotBuildStore, row: BotBuild, payload: dict) -> BotBuild:
    """把一次终态结果写进构建记录（回调与轮询共用）。"""
    row.status = build_status(payload) or row.status
    version = payload.get("version_code")
    if isinstance(version, int):
        row.version_code = version
    error = payload.get("error")
    row.error = str(error)[:300] if error else None
    row.result_received = True
    return store.save(row)


async def process_open_builds(
    app, *, store: BotBuildStore, gp_client, alert_admin=None, now: Optional[datetime] = None,
) -> dict:
    """处理还没处置的构建记录。返回 ``{"polled", "succeeded", "failed", "timeout"}``。"""
    reference = now or datetime.now(timezone.utc)
    stats = {"polled": 0, "succeeded": 0, "failed": 0, "timeout": 0}
    for row in store.list_open(limit=MAX_POLLS_PER_RUN):
        if row.build_id is None:
            # 请求就失败了的记录（已 consumed）不会走到这里；防御性兜底。
            row.consumed = True
            store.save(row)
            continue
        if not row.result_received:
            if _age_seconds(row, reference) > BUILD_TIMEOUT_SECONDS:
                stats["timeout"] += 1
                await _alert(alert_admin, row, "对方长时间没有构建结果")
                log.error("bot-build: %s 超时未收到构建结果（%ds），不自动重试",
                          row.build_key, BUILD_TIMEOUT_SECONDS)
                row.consumed = True
                store.save(row)
                continue
            payload = await _poll(gp_client, row)
            if payload is None:
                continue
            stats["polled"] += 1
            apply_result(store, row, payload)
        if row.result_received:
            if row.status == "succeeded":
                stats["succeeded"] += 1
                await _on_success(app, row)
            else:
                stats["failed"] += 1
                await _alert(alert_admin, row, f"构建{row.status or '失败'}")
                log.error("bot-build: %s 构建未成功 status=%s error=%s，状态留在「等待AAB包」",
                          row.build_key, row.status, row.error)
            row.consumed = True
            store.save(row)
    return stats


async def _poll(gp_client, row: BotBuild) -> Optional[dict]:
    """轮询一次；429 / 网络错误只记日志（下轮再试），401/403 视为终态失败。"""
    try:
        payload = await gp_client.get_build(row.build_id)
    except GpPackerRateLimited:
        log.warning("bot-build: 轮询被限流，下一轮再试（%s）", row.build_key)
        return None
    except GpPackerAuthError as exc:
        return {"status": "failed", "error": f"查构建状态被拒：{exc}"}
    except GpPackerError as exc:
        log.warning("bot-build: 轮询失败，下一轮再试（%s）：%s", row.build_key, exc)
        return None
    if build_status(payload) not in BUILD_TERMINAL_STATUSES:
        return None
    return payload


async def _on_success(app, row: BotBuild) -> None:
    """构建成功 → 状态改「等待提审」+ 按现有规则播报。"""
    result = await set_project_status(
        app, row.project_id, value=STATUS_WAITING_SUBMIT, actor="bot-build",
    )
    if not result.ok:
        log.error("bot-build: %s 构建成功但状态写回失败：%s（不播报）", row.build_key, result.error)
        await _alert(None, row, f"构建成功但状态写回失败：{result.error}")
        return
    log.info("bot-build: %s 构建成功，状态已改成「%s」", row.build_key, STATUS_WAITING_SUBMIT)
    refresher = getattr(app.state, "refresher", None)
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    cache = getattr(app.state, "cache", None)
    project = cache.get(row.project_id) if cache is not None else None
    if refresher is not None and project is not None:
        # 进待播队列 → 由 broadcast_pending_changes 按现有规则发（成功才出队、失败告警留队列）
        refresher.note_status_change(project)
    if broadcast_svc is not None and refresher is not None:
        await broadcast_svc.broadcast_pending_changes(refresher)


async def _alert(alert_admin, row: BotBuild, reason: str) -> None:
    if alert_admin is None:
        return
    try:
        await alert_admin(f"⚠ AAB 构建未完成：project={row.project_id} {reason}（状态留在「等待AAB包」）")
    except Exception:  # noqa: BLE001 —— 告警失败不影响主流程
        log.exception("bot-build: 管理员告警发送失败（%s）", row.build_key)


def _age_seconds(row: BotBuild, reference: datetime) -> float:
    return (reference - row.requested_at).total_seconds()
