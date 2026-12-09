"""群指令触发的 AAB 构建：轮询兜底 job（每分钟扫一次未处置的构建记录）。

回调（``/api/review/build-callback/{build_key}?token=``）是主路径；对方只投递一次、
可能投递失败，所以必须有轮询兜底。这个 job 只做「读状态 + 处置终态」，
不做任何客户群发送（成功后的播报走 ``broadcast_pending_changes`` 现有规则）。
"""
from __future__ import annotations

import logging

from apscheduler.triggers.interval import IntervalTrigger

log = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 60


def add_bot_build_job(
    scheduler, *, app, store, gp_client, bot_service=None, admin_chat_id: int = 0,
) -> bool:
    """注册轮询 job。缺 store / gp_client / scheduler 时不注册并返回 False。"""
    if scheduler is None or store is None or gp_client is None:
        return False

    from src.bot.build_result import process_open_builds

    async def _alert(text: str) -> None:
        """告警管理员私聊（不进客户群）。"""
        if bot_service is None or not admin_chat_id:
            log.warning("bot-build: 没有告警通道：%s", text)
            return
        from src.bot.notifications import notify_admin
        from src.bot.templates import escape_markdown_v2

        await notify_admin(bot_service, int(admin_chat_id), escape_markdown_v2(text))

    async def _run() -> None:
        try:
            await process_open_builds(
                app, store=store, gp_client=gp_client, alert_admin=_alert,
            )
        except Exception:  # noqa: BLE001 —— job 崩了不能被 scheduler 摘掉
            log.exception("bot-build: 轮询 job 崩了")

    scheduler.add_job(
        _run,
        trigger=IntervalTrigger(seconds=POLL_INTERVAL_SECONDS),
        id="bot-build-poll",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    return True
