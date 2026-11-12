"""播报 Markdown 文案模板。

render_broadcast() 产出 Telegram Markdown（PTB 客户端会再加 MarkdownV2 转义
的兼容层；这里用 PTB 默认 Markdown 即可，复杂字符如 . _ * 由 PTB 服务端校验）。

文案只保留三行（极简）：

📊 *PRJ-001 项目一*
▸ 当前状态：🟣 对方验收中

— 09-18 21:00 定时播报

超过 per_status_thresholds 阈值时 head 行追加 ⚠。

DISPLAY_TZ 在 main.py 启动时由 cfg.display_timezone 设置；不设就是 UTC。

播报触发源（trigger）：
- SCHEDULED：定时/cron/手动 /reload 全员播报 → footer 显示"定时播报"
- STATUS_CHANGE：状态变更被检测到（refresh diff / 商店上架监测 / 滞留提醒）→ "状态变更"
两种事件以 footer 文案区分，避免所有播报下面都写"自动播报"造成混淆。
"""
from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from src.models.payment import PaymentStatus
from src.models.project import Mapping, Project
from src.models.status import StatusCode

if TYPE_CHECKING:
    from src.web.cache import ProjectSummary


class BroadcastTrigger(str, Enum):
    """播报触发源。footer 用 TRIGGER_LABEL[trigger] 区分。"""
    SCHEDULED = "SCHEDULED"            # 定时 / cron / /reload 全员播报
    STATUS_CHANGE = "STATUS_CHANGE"    # 状态变更被检测到（refresh diff / 商店监测 / 滞留）


# 中文文案表。改这里就改所有 footer 后缀。
TRIGGER_LABEL: dict[BroadcastTrigger, str] = {
    BroadcastTrigger.SCHEDULED: "定时播报",
    BroadcastTrigger.STATUS_CHANGE: "状态变更",
}


# 由 main.py 在启动时根据 cfg.display_timezone 设置
DISPLAY_TZ: ZoneInfo | timezone = timezone.utc


def _set_display_tz(tz_name: str) -> None:
    """main.py 调用：按 cfg.display_timezone 设置全局显示时区。"""
    global DISPLAY_TZ
    try:
        DISPLAY_TZ = ZoneInfo(tz_name)
    except ZoneInfoNotFoundError:
        DISPLAY_TZ = timezone.utc


# Telegram MarkdownV2 reserved 字符(在普通文本和 entity 内部都要 \ 转义)
# 见 https://core.telegram.org/bots/api#markdownv2-style
_MD2_RESERVED = r"_*[]()~`>#+-=|{}.!"


def escape_markdown_v2(text: str) -> str:
    """转义 Telegram MarkdownV2 reserved 字符。

    用于用户/外部输入(钱包地址、项目编号、文件名等)在 caption/text 中作为
    字面文本插入时,避免被解析器当成 parts keyword,导致
    "Can't parse entities: character 'X' is reserved"。

    实现:把每个 reserved 字符前加 `\\`。注意 code/pre entity 内部的 reserved
    也要求 escape(按 Telegram 文档, ` ` ` ` 和 `\\` 是必须的,其他字符若不
    escape 在某些 entity 类型下会被解析出错,所以全部 escape 最稳妥)。
    """
    if not text:
        return text
    return "".join("\\" + ch if ch in _MD2_RESERVED else ch for ch in text)


def escape_code_entity(text: str) -> str:
    """代码实体(``` `...` ```)内部的内容转义。

    跟 escape_markdown_v2 不同：代码实体里 `.` `-` `(` 等保留字符是**合法**的,
    只有 `` ` `` 和 ``\\`` 需要转义。把 `.` 也转义的话用户会看到
    "com\\.example\\.game" 这种带反斜杠的包名。
    """
    if not text:
        return text
    return text.replace("\\", "\\\\").replace("`", "\\`")


STATUS_EMOJI: dict[StatusCode, str] = {
    StatusCode.ORDERED: "🔵",
    StatusCode.MAKING: "🟣",
    StatusCode.CLIENT_REVIEW: "🟠",
    StatusCode.REWORK: "🟠",
    StatusCode.WAITING_AAB: "🟡",
    StatusCode.WAITING_SUBMIT: "🟡",
    StatusCode.SUBMITTING: "🟡",
    StatusCode.FIRST_REVIEW_PASSED: "🟡",
    StatusCode.FIRST_REVIEW_REJECTED: "🔴",
    StatusCode.SECOND_REVIEW: "🟡",
    StatusCode.REMAKING: "🟠",
    StatusCode.PUBLISHED: "🟢",
    StatusCode.OFF_SHELF: "⚫",
}

STATUS_DISPLAY_CN: dict[StatusCode, str] = {
    StatusCode.ORDERED: "对方下单",
    StatusCode.MAKING: "我方制作中",
    StatusCode.CLIENT_REVIEW: "对方验收中",
    StatusCode.REWORK: "返工中",
    StatusCode.WAITING_AAB: "等待AAB包",
    StatusCode.WAITING_SUBMIT: "等待提审",
    StatusCode.SUBMITTING: "提审中",
    StatusCode.FIRST_REVIEW_PASSED: "一审通过",
    StatusCode.FIRST_REVIEW_REJECTED: "一审打回",
    StatusCode.SECOND_REVIEW: "复审中",
    StatusCode.REMAKING: "我方重做中",
    StatusCode.PUBLISHED: "已发布",
    StatusCode.OFF_SHELF: "已下架",
}


# 结算状态 -> 展示文案。bot 用"结算"口径（web 界面用 filters.PAYMENT_DISPLAY 的"回款"口径）。
PAYMENT_DISPLAY_CN: dict[PaymentStatus, str] = {
    PaymentStatus.PAID: "💰 已结算",
    PaymentStatus.UNPAID: "⚠️ 未结算",
}


def status_display_text(project: Project) -> str:
    """返回项目状态的展示文本：sheet 原文本 → STATUS_DISPLAY_CN → 状态码本身。"""
    if project.status_raw:
        return project.status_raw
    if project.status is not None:
        return STATUS_DISPLAY_CN.get(project.status, project.status.value)
    return ""


def payment_display_text(project: "Project | ProjectSummary") -> str:
    """返回结算状态的展示文本。

    PAID → 💰 已结算；UNPAID → ⚠️ 未结算。
    sheet 没有支付列（payment_status 为 None）时也按未结算显示——群内催款口径下，
    "没填"和"没付"同样需要被看见。
    """
    code = getattr(project, "payment_status", None)
    return PAYMENT_DISPLAY_CN.get(code, PAYMENT_DISPLAY_CN[PaymentStatus.UNPAID])


def _format_status_line(project: Project) -> str:
    if project.status is None and not project.status_raw:
        return "▸ 当前状态：未知"
    emoji = STATUS_EMOJI.get(project.status, "⚪") if project.status else "⚪"
    text = status_display_text(project) or (project.status.value if project.status else "未知")
    # 状态原文来自 sheet,是自由文本 —— 必须转义,否则 "制作中(第二版)" 这种
    # 带括号的写法会让整条播报被 Telegram 拒收(群里一条都收不到)。
    return f"▸ 当前状态：{emoji} {escape_markdown_v2(text)}"


def render_broadcast(
    project: Project,
    mapping: Mapping,
    now: datetime,
    exceeded_threshold: bool,
    *,
    trigger: BroadcastTrigger = BroadcastTrigger.SCHEDULED,
    responsible_person: Optional[str] = None,
    source_sheet_name: Optional[str] = None,
) -> str:
    name = escape_markdown_v2(project.project_name or "（未命名）")
    pkg = escape_code_entity(project.package_name or "—")
    # iOS 项目在标题前加 "[iOS] " 前缀;走 escape_markdown_v2 让 [ ] 转义,
    # 否则 MarkdownV2 parser 会因 reserved 字符拒绝消息。
    platform_prefix = escape_markdown_v2("[iOS] ") if project.platform == "ios" else ""
    head = f"📊 *{platform_prefix}`{escape_code_entity(project.project_id)}` {name}*"
    if exceeded_threshold:
        head += " ⚠"
    # 显示时区（用户在 cfg.display_timezone 配置，如 Asia/Shanghai）
    local_now = now.astimezone(DISPLAY_TZ)
    label = TRIGGER_LABEL[trigger]
    lines = [
        head,
        _format_status_line(project),
        f"▸ 包名：`{pkg}`",
        "",
        f"— `{local_now.strftime('%m-%d %H:%M')}` {label}",
    ]
    return "\n".join(lines)


def render_dryrun_preview(project: Project, mapping: Mapping, now: datetime,
                          *, trigger: BroadcastTrigger = BroadcastTrigger.SCHEDULED) -> str:
    body = render_broadcast(project, mapping, now, exceeded_threshold=False, trigger=trigger)
    # body 里有 `代码实体` 的反引号（项目编号/包名）。整个 body 被塞进 ``` 代码块,
    # 代码块内必须把 ` 和 \ 转义 —— 否则 Telegram 在第一个裸反引号处截断代码块,
    # 后半段变成裸文本，预览就乱了。
    safe_body = body.replace("\\", "\\\\").replace("`", "\\`")
    return f"🧪 *DRYRUN 预览*\n```\n{safe_body}\n```"