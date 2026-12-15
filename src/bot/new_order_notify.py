"""新建订单 → 往管理群发一条通知。

用户 2026-12-14：新建完订单要通知美术和技术开工，管理群收不到播报很麻烦。

硬边界（与状态播报的管理群副本同一套）：

- **开关默认关**（``src/bot/admin_copy.py::is_enabled``），关掉后一行消息都不发。
- **不受「有没有选客户群」限制**：没选客户群的新订单也要通知管理群。
- **同一 project_id 只发一条**（重复提交 / 重试不会重复通知）。
- **发送失败只记日志 + 留痕**，不重试、不回滚项目、不抛异常。
- 这条通知**承担**了「新建这条变化」的管理群那一份：发出前先
  ``admin_copy.mark_covered``，随后的 ORDERED 状态播报不会再给管理群发副本，
  管理群对一次新建只收一条。

文案里的编号 / 包名 / 群号放代码实体（``escape_code_entity``：只转义 `` ` `` 和
``\\``），其余自由文本整体 ``escape_markdown_v2`` —— 包名带 ``.``、编号带 ``-``、
群号带 ``-``，不处理的话整条会被 Telegram 拒收。
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from src.bot import admin_copy
from src.bot.templates import escape_code_entity, escape_markdown_v2

log = logging.getLogger(__name__)

# broadcast_log.status_code 的新取值（不改 schema，只多一个取值）。
STATUS_CODE_NEW_ORDER = "NEW_ORDER"


def render_new_order_text(
    *,
    project_id: str,
    project_name: str = "",
    package_name: str = "",
    status: str = "",
    chat_id: str = "",
    note: str = "",
    a_package: str = "",
    open_service_url: str = "",
    adjust_key: str = "",
) -> str:
    """新建订单通知文案（MarkdownV2）。"""
    lines = [
        "🆕 *新建订单*",
        f"▸ 编号：`{escape_code_entity(project_id)}`",
        f"▸ 名称：{escape_markdown_v2(project_name.strip() or '（未填）')}",
        f"▸ 包名：`{escape_code_entity(package_name.strip() or '—')}`",
        f"▸ 状态：{escape_markdown_v2(status.strip() or '已下单')}",
    ]
    cid = chat_id.strip()
    if cid:
        line = f"▸ 客户群：`{escape_code_entity(cid)}`"
        if note.strip():
            line += f" {escape_markdown_v2(note.strip())}"
        lines.append(line)
    else:
        lines.append("▸ 客户群：未关联")
    # 这三项有值才带（没填就不占版面）。
    for label, value in (
        ("A 包", a_package),
        ("开服地址", open_service_url),
        ("Adjust Key", adjust_key),
    ):
        text = (value or "").strip()
        if text:
            lines.append(f"▸ {label}：{escape_markdown_v2(text)}")
    return "\n".join(lines)


async def send_new_order_notification(
    app,
    *,
    project_id: str,
    project_name: str = "",
    package_name: str = "",
    status: str = "",
    chat_id: str = "",
    note: str = "",
    a_package: str = "",
    open_service_url: str = "",
    adjust_key: str = "",
) -> dict:
    """往管理群发一条新建订单通知。**任何失败都只体现在返回值里，不抛。**

    Returns:
        {"sent": int, "failed": int, "chat_ids": list[str], "skipped": str | None}
    """
    result: dict = {"sent": 0, "failed": 0, "chat_ids": [], "skipped": None}
    try:
        if not admin_copy.is_enabled(app=app):
            result["skipped"] = "disabled"
            return result
        if admin_copy.new_order_notified(project_id):
            result["skipped"] = "duplicate"
            return result

        bot_service = getattr(app.state, "bot_service", None)
        targets = admin_copy.admin_targets(app)
        if bot_service is None or not targets:
            log.warning("new order notify: 没有 bot 或管理群，跳过 project=%s", project_id)
            result["skipped"] = "no_target"
            return result

        # 先登记再发：即使发送失败，这条变化的管理群那一份也算「已处理」，
        # 随后的 ORDERED 状态播报不会再补一条副本（保证一次变化恰好一条）。
        admin_copy.mark_new_order_notified(project_id)
        admin_copy.mark_covered(project_id, status or "已下单")

        text = render_new_order_text(
            project_id=project_id,
            project_name=project_name,
            package_name=package_name,
            status=status,
            chat_id=chat_id,
            note=note,
            a_package=a_package,
            open_service_url=open_service_url,
            adjust_key=adjust_key,
        )
        store = getattr(app.state, "store", None)
        for target in targets:
            ok = False
            error: Optional[str] = None
            try:
                await bot_service.send_message(target, text)
                ok = True
                result["sent"] += 1
            except Exception as e:  # noqa: BLE001 —— 不重试、不连累项目创建
                error = f"{type(e).__name__}: {e}"
                result["failed"] += 1
                log.exception("new order notify: 发送到 %s 失败 project=%s", target, project_id)
            result["chat_ids"].append(target)
            if store is not None:
                try:
                    await asyncio.to_thread(
                        store.log_broadcast,
                        project_id=project_id,
                        chat_id=target,
                        status_code=STATUS_CODE_NEW_ORDER,
                        message_text=text,
                        sent_at=datetime.now(timezone.utc),
                        success=ok,
                        error=error,
                    )
                except Exception:  # noqa: BLE001
                    log.exception("new order notify: 写播报日志失败 project=%s", project_id)
        log.info(
            "new order notify: project=%s sent=%s failed=%s chats=%s",
            project_id, result["sent"], result["failed"], targets,
        )
    except Exception:  # noqa: BLE001 —— 通知是附加动作，绝不能连累项目创建
        log.exception("new order notify crashed (project=%s)", project_id)
    return result
