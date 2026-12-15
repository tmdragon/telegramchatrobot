"""通知消息的群投递：渲染好的文案发到目标群 + 逐群落库。

从 notify_service.py 拆出来，让那边专注"匹配 + 判定"，
这边专注"发 + 记"。
"""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Optional

log = logging.getLogger(__name__)


async def deliver(
    app,
    *,
    bot_service,
    chat_ids: list[str],
    text: str,
    dedup_key: str,
    notify_id: Optional[str],
    project_id: str,
) -> dict:
    """把 text 发到每个 chat_id，逐群记录发送结果。

    Returns:
        {"sent": int, "failed": int, "errors": list[str], "degraded": list[str]}

    ``degraded`` = MarkdownV2 ? Telegram ??????????????
    ??????????????????????????????
    """
    notify_log = getattr(app.state, "notify_log", None)
    sent = 0
    failed = 0
    errors: list[str] = []
    degraded: list[str] = []
    for chat_id in chat_ids:
        chat_ok = False
        chat_error: Optional[str] = None
        try:
            if await _send(bot_service, chat_id, text):
                degraded.append(chat_id)
                chat_error = "markdown rejected by telegram; plain text sent"
            sent += 1
            chat_ok = True
        except Exception as e:  # noqa: BLE001
            failed += 1
            chat_error = f"{type(e).__name__}: {e}"
            errors.append(f"{chat_id}: {chat_error}")
        if notify_log is not None:
            # 按群记成功/失败：多群时不能用一个累计计数当结论，
            # 否则第一个群失败会把后面成功的群也记成失败。
            await asyncio.to_thread(
                notify_log.record,
                dedup_key=dedup_key,
                notify_id=notify_id,
                project_id=project_id,
                chat_id=chat_id,
                success=chat_ok,
                error=chat_error,
            )
    return {"sent": sent, "failed": failed, "errors": errors, "degraded": degraded}


async def _send(bot_service, chat_id, text: str) -> bool:
    """发一条；返回是否被迫降级成纯文本。

    bot_service 没有 send_message_resilient（老对象 / 测试里的假对象）时，
    退回原来的 send_message，不改行为。
    """
    resilient = getattr(bot_service, "send_message_resilient", None)
    if not inspect.iscoroutinefunction(resilient):
        await bot_service.send_message(chat_id, text)
        return False
    return bool(await resilient(chat_id, text))


async def alert_delivery_problem(
    app, *, project_id: str, dedup_key: str, sent: int, failed: int,
    errors: list[str], degraded: list[str],
) -> list[str]:
    """客户群发送出了问题（真失败 / 被迫降级）→ 告警管理群。

    只告警管理群，**不向客户群发报错**；同一条通知只告一次（走告警去重）。
    """
    from src.web.notify_alerts import send_admin_alert

    bits = [f"project={project_id}", f"sent={sent}", f"failed={failed}"]
    if degraded:
        bits.append(f"degraded={len(degraded)}")
    if errors:
        bits.append("errors=" + "; ".join(errors)[:200])
    text = "⚠ 通知发送异常（客户群）：" + " ".join(bits)
    return await send_admin_alert(app, text, key=f"alert:notify-delivery:{dedup_key}")
