"""通知接口的异常告警：发管理员群。

两种告警：
1. 匹配不到项目 → 告警管理员群（通知没落地，人工去补项目或修调用方）
2. AD 信息冲突 → 不发客户群，只告警管理员群（让技术排查调用方）

告警目标群取 scheduler.yaml 的 admin_broadcast_chats（内部管理群）；
没配管理群时回退到 admin_chat_id（管理员私聊），保证告警不丢。
告警本身也走去重：同一条通知反复重试不会把管理群刷屏。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from datetime import datetime, timezone
from typing import Optional

from src.bot.notify_templates import (
    render_ad_conflict_alert,
    render_gp_notify_alert,
    render_status_write_alert,
    render_unmatched_alert,
)

log = logging.getLogger(__name__)

ALERT_PREFIX_UNMATCHED = "alert:unmatched:"
ALERT_PREFIX_AD_CONFLICT = "alert:ad-conflict:"
ALERT_PREFIX_GP_NOTIFY = "alert:gp-notify:"
ALERT_PREFIX_STATUS_WRITE = "alert:status-write:"
ALERT_PREFIX_BOT = "alert:bot:"


async def send_admin_alert(app, text: str, *, key: str = "") -> list[str]:
    """通用管理员告警（**纯文本入参**）：走 :func:`admin_targets`（管理群优先、回退私聊）+ 去重。

    群指令「测试通过」链路（写状态失败 / 发起构建失败 / 构建成功但状态没写回）都用它。
    与 :func:`send_alert` 的区别：``send_alert`` 的调用方（notify_templates 渲染出来的
    模板）**自己已经转义过**，所以那边直送；这里入参是随手拼的纯文本，必须在这里转义 ——
    ``BotService.send_message`` 强制 ``parse_mode="MarkdownV2"``，不转义整条会被 Telegram
    拒收（2026-12-09 实测三条告警全部 delivered=[]）。
    """
    from src.bot.templates import escape_markdown_v2

    # 先转义反斜杠本身（否则告警里带路径/转义序列时会出现 `\b` 这种非法转义），再转义保留字符。
    safe = escape_markdown_v2((text or "").replace("\\", "\\\\"))
    return await _send_alert(app, safe, key=key or (ALERT_PREFIX_BOT + text[:120]))


def admin_targets(app) -> list[str]:
    """告警目标 chat_id（管理群优先，回退管理员私聊）。

    admin_chat_id 可能是 0（secrets.yaml 里"0"表示没配管理员私聊），
    这时要跳过 —— 发到 chat 0 会被 Telegram 拒收，白白失败一次。
    """
    targets = []
    for cid in getattr(app.state, "admin_broadcast_chats", None) or []:
        cid = str(cid).strip()
        if cid and cid not in targets:
            targets.append(cid)
    if not targets:
        admin_chat_id = getattr(app.state, "admin_chat_id", None)
        # 0 / None / 负数都不是有效 chat_id
        if admin_chat_id and int(admin_chat_id) > 0:
            targets.append(str(admin_chat_id))
    return targets


async def send_alert(app, text: str, *, key: str) -> list[str]:
    """告警通道的公开入口：别的模块（如包名校验）复用同一条管理员群通道。"""
    return await _send_alert(app, text, key=key)


async def _send_alert(app, text: str, *, key: str) -> list[str]:
    """发一条告警到管理员群。返回实际送达的 chat_id 列表。

    发送失败不抛 —— 告警失败不应该把调用方的原始错误盖掉。
    """
    bot_service = getattr(app.state, "bot_service", None)
    if bot_service is None:
        return []
    targets = admin_targets(app)
    if not targets:
        log.warning("no admin chat configured; notify alert dropped")
        return []

    notify_log = getattr(app.state, "notify_log", None)
    window = int(getattr(app.state, "notify_dedup_window_seconds", 600))
    if notify_log is not None:
        try:
            dup = await asyncio.to_thread(notify_log.is_duplicate, key, window)
            if dup:
                return []
        except Exception:  # noqa: BLE001
            log.exception("notify alert dedup check failed")

    sent: list[str] = []
    for chat_id in targets:
        ok = False
        error: Optional[str] = None
        try:
            resilient = getattr(bot_service, "send_message_resilient", None)
            # 只有真的异步方法才用降级通道；MagicMock 自动生成的属性不是协程函数。
            if inspect.iscoroutinefunction(resilient):
                await resilient(chat_id, text)
            else:
                await bot_service.send_message(chat_id, text)
            sent.append(chat_id)
            ok = True
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            log.exception("notify alert send failed to %s", chat_id)
        if notify_log is not None:
            try:
                await asyncio.to_thread(
                    notify_log.record,
                    dedup_key=key,
                    notify_id=None,
                    project_id="",
                    chat_id=chat_id,
                    success=ok,
                    error=error,
                )
            except Exception:  # noqa: BLE001
                log.exception("notify alert log failed")
    return sent


async def alert_unmatched(app, *, project_id, package_name, apk_url, now=None) -> list[str]:
    """匹配不到项目 → 告警管理员群。返回送达的 chat_id。"""
    now = now or datetime.now(timezone.utc)
    text = render_unmatched_alert(
        project_id=project_id,
        package_name=package_name,
        apk_url=apk_url,
        now=now,
    )
    key = ALERT_PREFIX_UNMATCHED + "|".join(
        str(x or "") for x in (project_id, package_name, apk_url)
    )
    return await _send_alert(app, text, key=key)


async def alert_ad_conflict(
    app, *, project, request_ad_info: Optional[str], now=None
) -> list[str]:
    """AD 信息冲突 → 告警管理员群（不发客户群）。返回送达的 chat_id。"""
    now = now or datetime.now(timezone.utc)
    text = render_ad_conflict_alert(
        project_id=project.project_id,
        project_name=project.project_name,
        sheet_ad_info=project.adjust_key,
        request_ad_info=request_ad_info,
        now=now,
    )
    key = ALERT_PREFIX_AD_CONFLICT + "|".join(
        str(x or "") for x in (project.project_id, project.adjust_key, request_ad_info)
    )
    return await _send_alert(app, text, key=key)


async def alert_gp_notify_failed(app, *, project_id: str, error: str, now=None) -> list[str]:
    """给 gp-packer-server 发通知失败 → 告警管理员群。

    项目已经创建成功,这条告警只说明"对方没收到通知",不影响创建结果。
    """
    now = now or datetime.now(timezone.utc)
    text = render_gp_notify_alert(project_id=project_id, error=error, now=now)
    key = ALERT_PREFIX_GP_NOTIFY + "|".join(
        str(x or "") for x in (project_id, error)
    )
    return await _send_alert(app, text, key=key)


async def alert_status_write_failed(
    app, *, project_id: str, target_status: str, error: str, actor: str, now=None
) -> list[str]:
    """项目状态写回表格失败 → 告警管理员群。返回送达的 chat_id。

    主流程（通知已发 / 提审在跑）不受影响，这只是提醒去表格里手工补状态。
    """
    now = now or datetime.now(timezone.utc)
    text = render_status_write_alert(
        project_id=project_id,
        target_status=target_status,
        error=error,
        actor=actor,
        now=now,
    )
    key = ALERT_PREFIX_STATUS_WRITE + "|".join(
        str(x or "") for x in (project_id, target_status, actor)
    )
    return await _send_alert(app, text, key=key)
