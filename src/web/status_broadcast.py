"""状态变更播报:状态写成功之后,往该项目的客户群发一条简短通知。

背景(用户 2026-12-08):之前定的是「状态改动不播报客户群」,现在改成要播报 ——
状态改了,客户群里要看到。

规则:

- **触发时机**:状态**写成功**之后。挂钩点只有一个 ——
  ``src/web/status_writer.py::set_project_status``。通知接口写「对方验收中」、
  worker 写「复审中」,两处都走那一个入口,所以只播一次、不会各写一份。
- **写状态失败 → 不播报**(保持原行为:只记日志 + 告警管理员群)。
- **一个项目关联多个客户群 → 每个群发一条**(chat_id 去重)。
- **状态没真变**(已经是目标状态,写入被跳过)→ 不发。
- **播报失败 → 不影响状态写入**(状态已经写成功了):只记日志 + 告警管理员群。

文案::

    📢 项目 `PB-0566` 状态已更新为：对方验收中
    项目名：塔防
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Optional

from src.bot import admin_copy
from src.bot.admin_status_copy import send_admin_copies
from src.bot.templates import escape_code_entity, escape_markdown_v2
from src.web import broadcast_dedup

log = logging.getLogger(__name__)


def render_status_change_text(
    project_id: str, project_name: Optional[str], new_status: str
) -> str:
    """状态变更播报文案(MarkdownV2)。

    项目编号放代码实体(只转义 ` 和 \\),项目名和状态全文转义
    (项目名是自由文本,可能带 . - ( 等保留字符)。
    """
    pid = escape_code_entity(project_id)
    status = escape_markdown_v2(new_status)
    lines = [f"📢 项目 `{pid}` 状态已更新为：{status}"]
    name = (project_name or "").strip()
    if name:
        lines.append(f"项目名：{escape_markdown_v2(name)}")
    return "\n".join(lines)


async def customer_chat_ids(app, project_id: str) -> list[str]:
    """该项目的客户群 chat_id(enabled 的映射,去重,保持映射表顺序)。"""
    mapping_repo = getattr(app.state, "mapping_repo", None)
    if mapping_repo is None:
        return []
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all)
    except Exception:  # noqa: BLE001
        log.exception("status broadcast: 读群映射失败 project=%s", project_id)
        return []
    out: list[str] = []
    for m in mappings:
        if getattr(m, "project_id", "") != project_id:
            continue
        if not getattr(m, "enabled", False):
            continue
        cid = str(getattr(m, "chat_id", "") or "").strip()
        if cid and cid not in out:
            out.append(cid)
    return out


def _admin_targets(app) -> list[str]:
    """告警目标:管理群优先,回退管理员私聊(chat 0 / 负数不算)。"""
    targets: list[str] = []
    for cid in getattr(app.state, "admin_broadcast_chats", None) or []:
        cid = str(cid).strip()
        if cid and cid not in targets:
            targets.append(cid)
    if not targets:
        admin_chat_id = getattr(app.state, "admin_chat_id", None)
        if admin_chat_id and int(admin_chat_id) > 0:
            targets.append(str(admin_chat_id))
    return targets


async def _alert_admin(app, *, project_id: str, failed: int, actor: str) -> None:
    """播报失败 → 告警管理员群(整条转义,否则告警自己会被 Telegram 拒收)。"""
    bot_service = getattr(app.state, "bot_service", None)
    targets = _admin_targets(app)
    if bot_service is None or not targets:
        log.warning(
            "status broadcast: 播报失败但没有告警目标 project=%s failed=%s", project_id, failed
        )
        return
    text = escape_markdown_v2(
        f"⚠ 状态变更播报失败: project={project_id} failed={failed} actor={actor or 'unknown'}"
    )
    for chat_id in targets:
        try:
            await bot_service.send_message(chat_id, text)
        except Exception:  # noqa: BLE001
            log.exception("status broadcast: 告警发送失败 chat=%s", chat_id)


async def _copy_to_admin(
    app,
    *,
    project_id: str,
    project_name: Optional[str],
    new_status: str,
    customer_chat_ids: list[str],
) -> int:
    """状态变更播报的管理群副本（开关打开才发）。返回成功条数。

    与客户群那份彻底分开：不计入 sent/failed（不触发 ``_alert_admin``）、不进
    ``broadcast_dedup``、不重试 —— 失败只留一行 broadcast_log。
    发送与去重逻辑在 ``src/bot/admin_status_copy.py``（与 BroadcastSvc 那条路径共用）。
    """
    if not admin_copy.is_enabled(app=app):
        return 0
    return await send_admin_copies(
        bot_service=getattr(app.state, "bot_service", None),
        store=getattr(app.state, "store", None),
        admin_chats=admin_copy.admin_targets(app),
        customer_chats=customer_chat_ids,
        project_id=project_id,
        status=new_status,
        status_code=new_status,
        text=render_status_change_text(project_id, project_name, new_status),
    )


async def broadcast_status_change(
    app,
    *,
    project_id: str,
    project_name: Optional[str],
    new_status: str,
    actor: str = "",
) -> dict:
    """往该项目的客户群发一条状态变更播报。

    Returns:
        {"sent": int, "failed": int, "chat_ids": list[str]}
    """
    bot_service = getattr(app.state, "bot_service", None)
    if bot_service is None:
        log.warning("status broadcast: bot 没配置,跳过 project=%s", project_id)
        return {"sent": 0, "failed": 0, "chat_ids": []}

    chat_ids = await customer_chat_ids(app, project_id)
    if not chat_ids:
        log.info("status broadcast: 项目没有启用的客户群,跳过 project=%s", project_id)
        # 没有客户群映射：现有行为（只记日志、不告警）不动；管理群副本照发。
        await _copy_to_admin(
            app, project_id=project_id, project_name=project_name,
            new_status=new_status, customer_chat_ids=[],
        )
        return {"sent": 0, "failed": 0, "chat_ids": []}

    text = render_status_change_text(project_id, project_name, new_status)
    store = getattr(app.state, "store", None)
    sent = 0
    failed = 0
    for chat_id in chat_ids:
        ok = False
        error: Optional[str] = None
        try:
            await bot_service.send_message(chat_id, text)
            ok = True
            sent += 1
        except Exception as e:  # noqa: BLE001
            error = f"{type(e).__name__}: {e}"
            failed += 1
            log.exception("status broadcast: 发送到 %s 失败 project=%s", chat_id, project_id)
        if store is not None:
            try:
                await asyncio.to_thread(
                    store.log_broadcast,
                    project_id=project_id,
                    chat_id=chat_id,
                    status_code=new_status,
                    message_text=text,
                    sent_at=datetime.now(timezone.utc),
                    success=ok,
                    error=error,
                )
            except Exception:  # noqa: BLE001
                log.exception("status broadcast: 写播报日志失败 project=%s", project_id)

    log.info(
        "status broadcast: project=%s status=%s actor=%s sent=%s failed=%s chats=%s",
        project_id, new_status, actor or "-", sent, failed, chat_ids,
    )
    # 管理群副本（开关打开才发）：与客户群那份分开计，不影响 sent/failed、
    # 不影响 broadcast_dedup、不触发 _alert_admin。
    admin_copied = await _copy_to_admin(
        app, project_id=project_id, project_name=project_name,
        new_status=new_status, customer_chat_ids=chat_ids,
    )

    if sent > 0:
        # 登记「本进程已成功播报过这条变化」：refresher 的 first_refresh 去重用
        # （status_writer 这条路径只写 status_history、不写 project_state，
        #   重启后第一次刷新会把同一条变化再播一遍）。
        broadcast_dedup.record_sent(project_id, new_status)

    if failed:
        await _alert_admin(app, project_id=project_id, failed=failed, actor=actor)
    return {"sent": sent, "failed": failed, "chat_ids": chat_ids, "admin_copied": admin_copied}
