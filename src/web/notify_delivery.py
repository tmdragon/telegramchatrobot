"""通知消息的群投递：渲染好的文案发到目标群 + 逐群落库。

从 notify_service.py 拆出来，让那边专注"匹配 + 判定"，
这边专注"发 + 记"。
"""
from __future__ import annotations

import asyncio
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
        {"sent": int, "failed": int, "errors": list[str]}
    """
    notify_log = getattr(app.state, "notify_log", None)
    sent = 0
    failed = 0
    errors: list[str] = []
    for chat_id in chat_ids:
        chat_ok = False
        chat_error: Optional[str] = None
        try:
            await bot_service.send_message(chat_id, text)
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
    return {"sent": sent, "failed": failed, "errors": errors}
