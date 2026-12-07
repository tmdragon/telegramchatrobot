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
    """渲染一条通知消息。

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
    url = escape_code_entity(apk_url or "—")
    ad = escape_code_entity(ad_info or "—")

    lines = [
        f"📦 *`{pid}` {name}*",
        f"▸ 包名：`{pkg}`",
        f"▸ APK 下载地址：`{url}`",
        f"▸ AD 信息：`{ad}`",
        f"▸ 机器配置：{machine_text(machine_configured)}",
    ]
    if extra_note:
        lines.append(f"▸ 备注：{escape_markdown_v2(extra_note)}")
    lines.append("")
    lines.append(f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口")
    return "\n".join(lines)
