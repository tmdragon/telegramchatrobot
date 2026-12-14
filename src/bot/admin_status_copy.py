"""状态变更播报的管理群副本 —— 两条播报路径共用同一套发送逻辑。

两条路径：

- ``src/bot/broadcast.py::BroadcastSvc.broadcast_project``（refresh diff / 商店监测 / 滞留提醒）
- ``src/web/status_broadcast.py::broadcast_status_change``（status_writer 写状态成功之后）

硬边界（两条路径一致）：

- **不进** ``sent_customer_chats`` → 不触发自动发投放信息；
- **不写**客户群映射的 ``last_error``，不计入 ``failed``（不触发告警、不让客户群播报重新排队）；
- **不重试**：只发一次，失败只留痕（``broadcast_log`` 一行 ``success=0``）；
- **一次变化恰好一条**：同一条变化被重试多轮时靠 ``admin_copy.claim`` 只认领一次；
  新建通知已经承担过的那一条由 ``admin_copy.mark_covered`` 挡掉；
- 管理群恰好就是该项目的客户群时跳过（客户群那一份已经发过，不重复）。

开关由调用方判断（``admin_copy.is_enabled``），这里只管发。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Iterable, Optional

from src.bot import admin_copy

log = logging.getLogger(__name__)


async def send_admin_copies(
    *,
    bot_service: Any,
    store: Any,
    admin_chats: Iterable[str],
    customer_chats: Iterable[str] = (),
    project_id: str,
    status: Any,
    status_code: str,
    text: str,
) -> int:
    """把 ``text`` 发给管理群（跳过已经在 ``customer_chats`` 里的群）。返回成功条数。

    ``status`` 用来判「是不是同一条变化」（任意状态表示都行，内部 normalize）；
    ``status_code`` 是写进 ``broadcast_log.status_code`` 的取值。
    """
    if bot_service is None:
        return 0
    already = {str(c) for c in customer_chats}
    targets: list[str] = []
    for chat_id in admin_chats or []:
        cid = str(chat_id).strip()
        if cid and cid not in already and cid not in targets:
            targets.append(cid)
    if not targets:
        return 0
    if not admin_copy.claim(project_id, status):
        return 0

    copied = 0
    for chat_id in targets:
        ok = False
        error: Optional[str] = None
        try:
            await bot_service.send_message(chat_id, text)
            ok = True
            copied += 1
        except Exception as e:  # noqa: BLE001 —— 不重试、不连累客户群播报
            error = f"{type(e).__name__}: {e}"
            log.exception("admin copy: 发送到 %s 失败 project=%s", chat_id, project_id)
        if store is not None:
            try:
                await asyncio.to_thread(
                    store.log_broadcast,
                    project_id=project_id,
                    chat_id=chat_id,
                    status_code=status_code,
                    message_text=text,
                    sent_at=datetime.now(timezone.utc),
                    success=ok,
                    error=error,
                )
            except Exception:  # noqa: BLE001
                log.exception("admin copy: 写播报日志失败 project=%s", project_id)
    return copied
