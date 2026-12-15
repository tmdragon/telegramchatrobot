"""通知接口的群消息模板（MarkdownV2）。

跟 src/bot/templates.py 的定时播报是两条独立的文案线：
- 播报 = 项目状态变化（时间线播报）
- 通知 = 外部服务器说"这个项目的包好了"，把下载地址和基础信息发给客户群

文案固定五行 + 一行落款：
项目编号/项目名 / 包名 / APK 下载地址 / AD 信息 / 机器配置 / 时间。

转义规矩沿用 bot/templates.py：
- 值是 URL / 包名 / 编号 → 代码实体（escape_code_entity），只需转义 ` 和 \
- 值是自由文本（项目名）→ escape_markdown_v2
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from src.bot.markdown_links import render_url_value
from src.bot.templates import DISPLAY_TZ, escape_code_entity, escape_markdown_v2

MACHINE_DONE = "✅ 已完成"
MACHINE_NOT_DONE = "⏳ 未完成"
MACHINE_UNKNOWN = "— 未知"


def machine_text(machine_configured: Optional[bool]) -> str:
    """机器配置状态文案。None = 调用方没说 / 表里也没有 → 显示未知。"""
    if machine_configured is None:
        return MACHINE_UNKNOWN
    return MACHINE_DONE if machine_configured else MACHINE_NOT_DONE


def render_notify_message(
    *,
    project_id: str,
    project_name: Optional[str],
    package_name: Optional[str],
    apk_url: Optional[str],
    ad_info: Optional[str],
    machine_configured: Optional[bool],
    now: datetime,
    extra_note: Optional[str] = None,
) -> str:
    """渲染一条通知消息（发客户群）。

    Args:
        project_id: 项目编号（表里的原始写法）。
        project_name: 项目名；为空时用占位。
        package_name: 包名；为空时用占位。
        apk_url: APK 下载地址；为空时用占位。
        ad_info: 广告信息（ADJUST KEY / ADJUST 备注）；为空时用占位。
        machine_configured: 机器是否配置完成；None = 未知。
        now: 落款时间（UTC）。
        extra_note: 调用方附加的一句话（可选）。
    """
    name = escape_markdown_v2(project_name or "（未命名）")
    pid = escape_code_entity(project_id)
    pkg = escape_code_entity(package_name or "—")
    ad = escape_code_entity(ad_info or "—")

    lines = [
        f"📦 *`{pid}` {name}*",
        f"▸ 包名：`{pkg}`",
        f"▸ APK 下载地址：{render_url_value(apk_url)}",
        f"▸ AD 信息：`{ad}`",
        f"▸ 机器配置：{machine_text(machine_configured)}",
    ]
    if extra_note:
        lines.append(f"▸ 备注：{escape_markdown_v2(extra_note)}")
    lines.append("")
    lines.append(f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口")
    return "\n".join(lines)


def render_unmatched_alert(
    *,
    project_id: Optional[str],
    package_name: Optional[str],
    apk_url: Optional[str],
    now: datetime,
) -> str:
    """匹配不到项目时的告警（发管理员群）。

    让管理员知道"有个通知没落地"，好去补项目或修调用方。
    """
    pid = escape_code_entity(project_id or "—")
    pkg = escape_code_entity(package_name or "—")
    url = escape_code_entity(apk_url or "—")
    lines = [
        "⚠️ *通知未匹配到项目*",
        f"▸ 项目编号：`{pid}`",
        f"▸ 包名：`{pkg}`",
        f"▸ APK 下载地址：`{url}`",
        "",
        "该通知没有发到任何客户群 —— 请检查项目编号/包名是否与后台项目列表一致。",
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口",
    ]
    return "\n".join(lines)


def render_ad_conflict_alert(
    *,
    project_id: str,
    project_name: Optional[str],
    sheet_ad_info: Optional[str],
    request_ad_info: Optional[str],
    now: datetime,
) -> str:
    """AD 信息冲突时的告警（发管理员群，不发客户群）。

    冲突 = 调用方传的 ad_info 跟后台表里的 ADJUST KEY 不一致。
    按用户决定：以后台为准，并且不把这条通知发到客户群，
    改为通知管理员群，让技术排查调用方为什么传了不一样的 AD。
    """
    name = escape_markdown_v2(project_name or "（未命名）")
    pid = escape_code_entity(project_id)
    sheet_ad = escape_code_entity(sheet_ad_info or "—")
    req_ad = escape_code_entity(request_ad_info or "—")
    hint = escape_markdown_v2(
        "以后台为准，本条通知没有发到客户群。请技术排查调用方传入的 AD 信息。"
    )
    lines = [
        "⚠️ *通知 AD 信息冲突 — 未发送客户群*",
        f"▸ 项目：`{pid}` {name}",
        f"▸ 后台 AD 信息：`{sheet_ad}`",
        f"▸ 调用方传入：`{req_ad}`",
        "",
        hint,
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口",
    ]
    return "\n".join(lines)


def render_status_write_alert(
    *,
    project_id: str,
    target_status: str,
    error: str,
    actor: str,
    now: datetime,
) -> str:
    """状态写回表格失败时的告警（发管理员群）。

    写状态是附加动作：通知已经发出去了 / 提审已经在跑了，这里只是告诉管理员
    "表格里的状态没跟着改"，好去表格里手工补。
    """
    pid = escape_code_entity(project_id)
    target = escape_markdown_v2(target_status or "—")
    err = escape_markdown_v2(error or "unknown error")
    who = escape_markdown_v2(actor or "—")
    lines = [
        "⚠️ *项目状态写回表格失败*",
        f"▸ 项目编号：`{pid}`",
        f"▸ 目标状态：{target}",
        f"▸ 触发方：{who}",
        f"▸ 错误：{err}",
        "",
        "主流程不受影响（通知已发出 / 提审在跑），但表格里的状态没跟着改，请手工补。",
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 状态写回",
    ]
    return "\n".join(lines)


def render_gp_notify_alert(
    *,
    project_id: str,
    error: str,
    now: datetime,
) -> str:
    """给 gp-packer-server 发通知失败时的告警(发管理员群)。

    项目本身已经创建成功(这不影响创建),只是对方没收到 App ID 变更通知。

    转义：这个模板经 ``notify_alerts.alert_gp_notify_failed`` → ``_send_alert``
    **直送** ``bot_service.send_message``（强制 MarkdownV2），那条路径不做转义，
    所以这里必须自己转义干净（2026-12-09 复核：标题里的 ``gp-packer`` 和正文里的
    半角括号没转义 → 整条被 Telegram 拒收，管理群永远收不到）。
    """
    pid = escape_code_entity(project_id)
    err = escape_markdown_v2(error or "unknown error")
    title = escape_markdown_v2("gp-packer 通知发送失败")
    hint1 = escape_markdown_v2(
        "项目已创建成功(不受影响),但 gp-packer-server 没收到 App ID 变更通知。"
    )
    hint2 = escape_markdown_v2(
        "请检查:token 是否带 notifications 授权 / 网络 / 对方限流(60 次每分钟)。"
    )
    lines = [
        f"⚠️ *{title}*",
        f"▸ 项目编号：`{pid}`",
        f"▸ 错误：{err}",
        "",
        hint1,
        hint2,
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口",
    ]
    return "\n".join(lines)
