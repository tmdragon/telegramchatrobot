"""群里「测试通过」指令：把项目状态改成「等待提审」，不用回后台。

**主写法（推荐）**::

    /测试通过 PB-0596

斜杠开头的消息 Telegram 一定会投递给群里的机器人，**不受隐私模式影响**。
带 ``@`` 提及的普通写法同样支持（群里 @ 机器人时，隐私模式下也会投递）::

    测试通过 PB-0596
    @prjManager_bot 测试通过 PB-0596
    测试通过 PB-0596 @prjManager_bot
    /测试通过@prjManager_bot PB-0596

规则（用户 2026-12-09 拍板）：

- 只有**管理员本人**（``from_user.id == admin_chat_id``，实测该账号就是
  ``@zhuangtailianghao``）发的指令才生效；群里其他任何人（包括客户）发的一律
  **静默忽略**——不回执、不提示、不碰表格。
- **状态前置校验**：只有当前状态归一化后是 :data:`StatusCode.CLIENT_REVIEW`
  （「对方验收中」——测试包链接发到客户群后的状态）才能用这条指令；其它状态一律拒绝，
  不写表格、不改任何东西，并在同群回一句带编号和当前状态的提示（只记日志，不告警）。
- 编号**模糊匹配**，但候选范围只有**当前这个群关联且启用的项目**：
  忽略大小写、忽略连字符/空格/括号等分隔差异（``pb-0596``、``PB0596``、``PB-0596``
  是同一个）；精确匹配优先；命中多个 → 拒绝并列出候选；命中 0 个 → 提示本群没有。
  不在本群的项目**永远不会被匹配到**。
- 一条指令只处理一个项目编号，不做批量。
- 状态值用系统里真实存在的 :data:`StatusCode.WAITING_AAB`（表格写法「等待AAB包」）：
  状态先写成「等待AAB包」，同时向 gp-packer 发起一次 AAB 构建（``POST /api/v1/builds``）；
  构建成功后由 :mod:`src.bot.build_result` 把状态改成「等待提审」并按现有规则播报。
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
TARGET_STATUS = StatusCode.WAITING_AAB
# 写进表格的写法（与表格里其它状态同风格的中文）
SHEET_VALUE = "等待AAB包"

# 开头允许若干个 @提及（群里 @ 机器人），后面可带斜杠；「测试通过」后面允许紧跟 @机器人名
_HEAD_RE = re.compile(r"^\s*(?:@\S+\s+)*/?测试通过(?:@\S+)?\s*[：:,，]?\s*(?P<rest>.*)$")
# 结尾的 @提及
_TAIL_MENTIONS_RE = re.compile(r"(?:\s+@\S+)+\s*$")
# 用来判断「这条消息是不是在跟我说这件事」（没带编号时给个用法提示）
PREFIX_RE = re.compile(r"^\s*(?:@\S+\s+)*/?测试通过")
# 含「测试通过」就记一条诊断日志：以后再遇到「机器人没反应」，
# 能直接区分是 Telegram 没投递，还是解析/权限没通过。
MENTION_ANY_RE = re.compile(r"测试通过")
# 模糊匹配时「包含匹配」的最小长度（太短会命中一堆）
_MIN_PARTIAL_LEN = 3


def _normalize(text: str | None) -> str:
    """忽略大小写与一切分隔符（连字符、空格、括号、点、下划线、全角括号…）。"""
    return re.sub(r"[^0-9a-z]", "", (text or "").lower())


def parse_command(text: str) -> tuple[bool, str]:
    """解析指令文本 → (是不是这条指令, 编号输入)。

    去掉首尾的 @提及之后，要求「测试通过」后面紧跟编号（编号必须以字母数字开头）。
    """
    match = _HEAD_RE.match(text or "")
    if match is None:
        return False, ""
    rest = _TAIL_MENTIONS_RE.sub("", match.group("rest") or "").strip()
    if not rest or not re.match(r"^[A-Za-z0-9]", rest):
        return True, ""
    return True, rest


def resolve_project_id(raw: str, group_project_ids: list[str]) -> tuple[str | None, list[str]]:
    """在本群关联的项目里解析编号输入 → (项目编号 | None, 候选列表)。

    顺序：精确（忽略大小写）→ 归一化后完全一致 → 归一化后包含（输入至少 3 位）。
    命中多个一律不猜，返回候选让用户重发。
    """
    raw = (raw or "").strip()
    candidates = [pid for pid in group_project_ids if pid]
    if not raw or not candidates:
        return None, []

    exact = [pid for pid in candidates if pid.lower() == raw.lower()]
    if len(exact) == 1:
        return exact[0], []
    if len(exact) > 1:
        return None, sorted(exact)

    key = _normalize(raw)
    if not key:
        return None, []
    same = [pid for pid in candidates if _normalize(pid) == key]
    if len(same) == 1:
        return same[0], []
    if len(same) > 1:
        return None, sorted(same)

    if len(key) >= _MIN_PARTIAL_LEN:
        partial = [pid for pid in candidates if key in _normalize(pid)]
        if len(partial) == 1:
            return partial[0], []
        if len(partial) > 1:
            return None, sorted(partial)
    return None, []


def _status_text(project) -> str:
    from src.bot.templates import status_display_text

    return status_display_text(project) or (project.status_raw or "未知")


async def _alert_admin(context, text: str) -> None:
    """告警**管理群**（走 ``notify_alerts.send_admin_alert`` → ``admin_targets()``，
    管理群优先、回退私聊、带去重）。告警本身失败不影响主流程。"""
    app = context.bot_data.get("app")
    if app is None:
        log.warning("status_command: 没有 app，无法告警管理群：%s", text)
        return
    try:
        from src.web.notify_alerts import send_admin_alert

        await send_admin_alert(app, text)
    except Exception:  # noqa: BLE001
        log.exception("status_command: 管理群告警发送失败：%s", text)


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

    text = message.text or ""
    user = update.effective_user
    chat = update.effective_chat
    chat_id_str = str(chat.id) if chat else ""
    admin_id = context.bot_data.get("admin_chat_id", 0)
    is_admin = user is not None and user.id == admin_id

    if MENTION_ANY_RE.search(text):
        log.info(
            "status_command: 收到含「测试通过」的消息 user=%s chat=%s admin=%s text=%r",
            user.id if user else None, chat_id_str, is_admin, text[:120],
        )

    # 1) 只有管理员本人的账号有效；其他任何人一律静默忽略（不回执、不提示、不碰表格）
    if not is_admin:
        return

    looks_like, raw_input = parse_command(text)
    if not looks_like:
        return
    if not raw_input:
        await message.reply_text("用法：/测试通过 <项目编号>\n例：/测试通过 PB-0596")
        return

    # 2) 候选范围 = 本群关联且启用的项目；不在本群的一律匹配不到
    mapping_repo = context.bot_data.get("mapping_repo")
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all) if mapping_repo else []
    except Exception as exc:  # noqa: BLE001
        log.exception("status_command: 读取映射表失败")
        await _alert_admin(context, f"⚠ 测试通过指令失败：映射表读取失败 {type(exc).__name__}")
        await message.reply_text("❌ 暂时无法处理（映射表读取失败），状态未改动。")
        return
    group_pids = [
        m.project_id for m in mappings
        if str(m.chat_id) == chat_id_str and m.enabled and m.project_id
    ]

    project_id, ambiguous = resolve_project_id(raw_input, group_pids)
    if project_id is None:
        if ambiguous:
            listed = "\n".join(f"• {pid}" for pid in ambiguous[:10])
            await message.reply_text(
                f"⚠ 本群有多个项目匹配「{raw_input}」，请用完整编号重发：\n{listed}"
            )
        else:
            await message.reply_text(f"❓ 本群没有匹配 {raw_input} 的项目。")
        return

    cache = context.bot_data["cache"]
    project = cache.get(project_id)
    if project is None:
        await message.reply_text(f"❓ 未找到项目 {project_id}（可能还没同步到后台），状态未改动。")
        return

    # 2.5) 状态前置校验：只有「对方验收中」（测试包已发到客户群）才能用这条指令。
    #      以**归一化后**的状态判断（不只比表格原始中文）；不符合一律拒绝，
    #      不写表格、不改任何东西、不告警（这是正常拦截不是故障），只记一条日志。
    from src.models.status import normalize

    current_code = normalize(getattr(project, "status_raw", None)) or getattr(project, "status", None)
    if current_code is not StatusCode.CLIENT_REVIEW:
        current_text = _status_text(project)
        log.info(
            "status_command: 拒绝 %s：当前状态 %s（%s）不是「对方验收中」，状态未改动",
            project_id, current_text, getattr(current_code, "value", current_code),
        )
        await message.reply_text(
            f"⛔ {project_id} 当前是「{current_text}」，"
            "只有「对方验收中」的包才能用这条指令，状态未改动。"
        )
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

    # 3) 先向 gp-packer 发起打 AAB —— **成功发起（拿到 build_id / 409 领养）才写状态**
    #    （用户 2026-12-09 口径：请求没发成功 → 状态保持「对方验收中」，不写表、
    #     不改本地快照、不进播报队列，只告警管理群 + 结构化日志。）
    #    幂等键用**本次变更之前**的状态时间（进入「对方验收中」的那一刻），
    #    这样同一次「验收中」里无论指令被触发几次，构建键都一样、不会重复发起构建。
    spreadsheet_id, sheet_name, row, col = cell
    store = context.bot_data["store"]
    now = datetime.now(timezone.utc)
    episode_at = await _episode_at(store, project, now)
    try:
        result = await _trigger_aab_build(context, project_id, episode_at)
    except Exception as exc:  # noqa: BLE001 —— sqlite / 未预期异常不能一路抛到 PTB
        # 兜底（F5/L1）：客户群给一句**与事实一致**的固定文案（不含内部细节）、
        # 管理群告警写清真实情况、状态保持不变。
        # 注意：异常可能发生在「请求已经发出去、对方已建构建」之后（例如落库时 sqlite 崩），
        # 所以不能说「请求没发成功」；也不能说「已发起」——两种情况都可能。
        log.exception("status_command: 发起打 AAB 时未预期异常 project=%s", project_id)
        await _alert_admin(
            context,
            f"⚠ 测试通过：{project_id} 处理打 AAB 时内部异常 {type(exc).__name__}，"
            "状态未改动；请求可能已经发给对方，请核对构建记录后再决定是否重发指令",
        )
        await message.reply_text(f"⚠ {project_id} {_INTERNAL_ERROR_LINE}")
        return
    if not result["ok"]:
        # 对方返回的 detail / HTTP 状态码 / 授权信息只进管理群告警与结构化日志
        # （trigger_build 里已经告警 + log.error），客户群只有这一句固定文案。
        await message.reply_text(f"⚠ {project_id} {_BUILD_FAILED_LINE}")
        return

    # 4) 写表格（与后台内联编辑同一套：update_cell + 写后校验）
    try:
        verified = await asyncio.to_thread(
            sheet_repo.update_cell, spreadsheet_id, sheet_name, row, col, SHEET_VALUE,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("status_command: 写状态失败 project=%s（打 AAB 已发起 build_id=%s）",
                      project_id, result["build_id"])
        await _alert_admin(
            context,
            f"⚠ 测试通过：{project_id} 打 AAB 已发起（build_id={result['build_id']}），"
            f"但状态写回失败 {type(exc).__name__}，状态未改动（仍为「{old_text}」）",
        )
        # 此时构建**已经发起成功**，只是表格没写成 —— 文案必须与事实一致（F4），
        # 且同样不得含对方 detail。
        await message.reply_text(f"⚠ {project_id} {_WRITE_FAILED_LINE}")
        return

    # 5) 同步内存态 + 持久化（不回播报：回执就是这条消息）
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

    # 6) 审计：谁 / 哪个群 / 项目 / 原状态 → 新状态 / 时间
    store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"bot:{project_id}", "telegram", "bot_status_change",
            now, actor_id=str(user.id), before=old_text,
            after=f"{TARGET_STATUS.value}|chat={chat_id_str}",
        )
    )

    # 7) 回执（同群，纯文本：编号里的 - 是 MarkdownV2 保留字符）
    adopted = "（对方已有构建在跑，已领养）" if result.get("adopted") else ""
    if result.get("build_id") is None:
        # 复用了一条「已发起但还没记到 build_id」的记录（崩溃窗口）：结果由轮询 job 接手
        build_line = "▸ 打 AAB 已发起（结果由后台轮询接手）"
    else:
        build_line = f"▸ 已发起打 AAB（build_id={result['build_id']}）{adopted}"
    await message.reply_text(
        f"✅ {project_id} 状态已更新\n"
        f"▸ 原状态：{old_text}\n"
        f"▸ 新状态：{SHEET_VALUE}\n"
        f"{build_line}"
    )


# 客户群回执里**绝不能**出现对方返回的 detail / HTTP 状态码 / 授权信息 —— 那些只进
# 管理群告警和结构化日志。两句固定文案，各自与事实一致（F4）：
_BUILD_FAILED_LINE = "打 AAB 请求这次没发成功，已通知管理员，项目状态未改动"
_WRITE_FAILED_LINE = "状态这次没写成功，已通知管理员处理，项目状态未改动"
# 未预期异常（sqlite 等）时用：请求**可能已经发出去了**，所以不能断言「没发成功」。
_INTERNAL_ERROR_LINE = "这次处理没走完，已通知管理员处理，项目状态未改动"


async def _episode_at(store, project, now: datetime) -> datetime:
    """幂等键里的「本次验收周期」锚点：进入「对方验收中」的那一刻。

    取值顺序（F3：不能退化成一个每次都变的当前时间，否则幂等拦不住重复发起）：

    1. 内存快照的 ``project.status_changed_at``；
    2. 本地持久化快照 ``store.get_project_state()`` 里的 ``status_changed_at``
       —— BackgroundRefresher 就是靠它跨 refresh / 跨重启保持状态时间不变，
       所以它在同一次验收里是稳定的；
    3. 都没有（全新项目、从未 refresh 过）才退回 ``now``，并记一条 warning。

    第 3 档基本走不到：真走到时项目此前不会有构建记录，而第一次指令成功后状态已写成
    「等待AAB包」，状态门会拦下第二条指令，不会因此重复发起。
    """
    if project.status_changed_at:
        return project.status_changed_at
    try:
        state = await asyncio.to_thread(store.get_project_state, project.project_id)
    except Exception:  # noqa: BLE001 —— 读本地快照失败不能影响指令
        state = None
    if state is not None and state[1] is not None:
        return state[1]
    log.warning("status_command: %s 快照里没有状态时间，幂等键退回当前时间", project.project_id)
    return now


async def _trigger_aab_build(context, project_id: str, episode_at) -> dict:
    """向 gp-packer 发起 AAB 构建，返回 ``trigger_build`` 的结果字典。

    **任何失败都不抛**：调用方按 ``result["ok"]`` 决定写不写状态
    （口径：没发成功 → 状态保持「对方验收中」不动）。
    """
    gp_client = context.bot_data.get("gp_packer_client")
    bot_build_store = context.bot_data.get("bot_build_store")
    callback_base = context.bot_data.get("review_callback_base_url") or ""
    if gp_client is None or bot_build_store is None or not callback_base:
        detail = "未配置 gp-packer 或回调地址，未发起打 AAB"
        log.error("status_command: %s %s", project_id, detail)
        await _alert_admin(context, f"⚠ 测试通过：{project_id} {detail}（状态未改动）")
        return {"ok": False, "build_id": None, "adopted": False, "error": detail,
                "status": "not_configured", "reused": False}

    from src.bot.build_trigger import trigger_build

    async def _alert(text: str) -> None:
        await _alert_admin(context, text)

    return await trigger_build(
        gp_client=gp_client, store=bot_build_store, callback_base=callback_base,
        project_id=project_id, appid=project_id,          # appid = 项目编号原样（与建项目通知一致）
        changed_at=episode_at, alert_admin=_alert,
    )
