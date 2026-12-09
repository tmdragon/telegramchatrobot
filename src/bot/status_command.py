"""群里「测试通过」指令：把项目状态改成「等待提审」，不用回后台。

用法（在客户群里直接发，只有管理员本人的 Telegram 账号有效）::

    测试通过 AAW-0387
    测试通过：AAW-0387

规则（用户 2026-12-09 拍板）：

- 只有**管理员本人**（``from_user.id == admin_chat_id``）发的指令才生效；群里其他任何人
  （包括客户）发的一律**静默忽略**——不回执、不提示，避免刷屏。
- 只认**当前这个群**关联的项目；项目不属于这个群就拒绝，并回一句提示。
- 一条指令直接生效，不二次确认；成功后同群回一条回执（编号 / 原状态 / 新状态）。
- 状态值用系统里真实存在的 :data:`StatusCode.WAITING_SUBMIT`（表格写法「等待提审」）。
- 写入走和后台改状态**同一套**写路径（``SheetRepo.update_cell`` + 写后校验）；
  写失败 → 告警管理员、状态不变、绝不假装成功。
- 写完**不播报**（回执已经是一条消息）：同步 refresher 快照与 project_state，
  下一次刷新做 diff 时不会再把这次变化当变更播一遍。
- 每次都写审计：谁（telegram user id）、哪个群、项目编号、原状态 → 新状态、时间。
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from uuid import uuid4

from telegram import Update
from telegram.ext import ContextTypes

from src.models.review import ReviewAudit
from src.models.status import StatusCode

log = logging.getLogger(__name__)

# 目标状态：系统里真实存在的状态（不是新造的）
TARGET_STATUS = StatusCode.WAITING_SUBMIT
# 写进表格的写法（与表格里其它状态同风格的中文）
SHEET_VALUE = "等待提审"

# 「测试通过 AAW-0387」/「测试通过：AAW-0387」；编号允许括号与点（项目编号里真的有）
COMMAND_RE = re.compile(
    r"^\s*测试通过\s*[：:,，]?\s*(?P<pid>[A-Za-z0-9][A-Za-z0-9._\-()（）]*)\s*$"
)
# 只用来判断「这条消息是不是在跟我说这件事」（没带编号时给个用法提示）
PREFIX_RE = re.compile(r"^\s*测试通过")


def _status_text(project) -> str:
    from src.bot.templates import status_display_text

    return status_display_text(project) or (project.status_raw or "未知")


async def _alert_admin(context, text: str) -> None:
    """写失败时告警管理员私聊（不进客户群）。告警本身失败不影响主流程。"""
    try:
        from src.bot.notifications import notify_admin
        from src.bot.templates import escape_markdown_v2

        await notify_admin(
            context.bot_data["bot_service"],
            context.bot_data.get("admin_chat_id", 0),
            escape_markdown_v2(text),
        )
    except Exception:  # noqa: BLE001
        log.exception("status_command: 管理员告警发送失败：%s", text)


def _find_status_cell(project):
    """在快照里找到「状态」单元格 → (spreadsheet_id, sheet_name, row, col)。"""
    for sv in project.sheets:
        for field in sv.fields:
            if field.recognized_as == "status":
                return sv.spreadsheet_id, sv.sheet_name, field.row_index, field.column_index
    return None


async def test_pass_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not (message.text or "").strip():
        return

    # 1) 只有管理员本人的账号有效；其他任何人一律静默忽略（不回执、不提示）
    user = update.effective_user
    admin_id = context.bot_data.get("admin_chat_id", 0)
    if user is None or user.id != admin_id:
        return

    text = message.text or ""
    match = COMMAND_RE.match(text)
    if match is None:
        if PREFIX_RE.match(text):
            await message.reply_text("用法：测试通过 <项目编号>\n例：测试通过 AAW-0387")
        return
    project_id = match.group("pid").strip()

    chat = update.effective_chat
    chat_id_str = str(chat.id) if chat else ""

    # 2) 只认本群关联的项目
    mapping_repo = context.bot_data.get("mapping_repo")
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all) if mapping_repo else []
    except Exception as exc:  # noqa: BLE001
        log.exception("status_command: 读取映射表失败")
        await _alert_admin(context, f"⚠ 测试通过指令失败：映射表读取失败 {type(exc).__name__}")
        await message.reply_text("❌ 暂时无法处理（映射表读取失败），状态未改动。")
        return
    if not any(m.project_id == project_id and str(m.chat_id) == chat_id_str and m.enabled
               for m in mappings):
        await message.reply_text(f"⛔ 项目 {project_id} 不在本群，无法在这里改它的状态。")
        return

    cache = context.bot_data["cache"]
    project = cache.get(project_id)
    if project is None:
        await message.reply_text(f"❓ 未找到项目 {project_id}（可能还没同步到后台），状态未改动。")
        return

    cell = _find_status_cell(project)
    if cell is None:
        await _alert_admin(context, f"⚠ 测试通过指令失败：{project_id} 快照里找不到「状态」列")
        await message.reply_text("❌ 表格里找不到「状态」列，状态未改动。")
        return

    old_text = _status_text(project)
    sheet_repo = context.bot_data.get("sheet_repo")
    if sheet_repo is None:
        await _alert_admin(context, "⚠ 测试通过指令失败：sheet_repo 未注入")
        await message.reply_text("❌ 后台写表通道不可用，状态未改动。")
        return

    # 3) 写表格（与后台内联编辑同一套：update_cell + 写后校验）
    spreadsheet_id, sheet_name, row, col = cell
    try:
        verified = await asyncio.to_thread(
            sheet_repo.update_cell, spreadsheet_id, sheet_name, row, col, SHEET_VALUE,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("status_command: 写状态失败 project=%s", project_id)
        await _alert_admin(
            context,
            f"⚠ 测试通过指令写状态失败：project={project_id} {type(exc).__name__}，状态未改动",
        )
        await message.reply_text("❌ 写状态失败，状态未改动（已通知管理员）。")
        return

    # 4) 同步内存态 + 持久化（不回播报：回执就是这条消息）
    now = datetime.now(timezone.utc)
    store = context.bot_data["store"]
    cache.update_field_value(project_id, spreadsheet_id, sheet_name, row, col, verified)
    project.status = TARGET_STATUS
    project.status_raw = verified
    project.status_changed_at = now
    store.record_status(project_id, TARGET_STATUS.value, now)
    store.upsert_project_state(project_id, TARGET_STATUS.value, now)

    refresher = context.bot_data.get("refresher")
    if refresher is not None:
        # 只同步快照、不进待播队列 → 下一次 refresh 的 diff 不会再播一遍
        refresher.sync_status_silently(project)

    # 5) 审计：谁 / 哪个群 / 项目 / 原状态 → 新状态 / 时间
    store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"bot:{project_id}", "telegram", "bot_status_change",
            now, actor_id=str(user.id), before=old_text,
            after=f"{TARGET_STATUS.value}|chat={chat_id_str}",
        )
    )

    # 6) 回执（同群，纯文本：编号里的 - 是 MarkdownV2 保留字符）
    await message.reply_text(
        f"✅ {project_id} 状态已更新\n"
        f"▸ 原状态：{old_text}\n"
        f"▸ 新状态：{SHEET_VALUE}"
    )
