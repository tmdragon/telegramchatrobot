"""通知接口「包名校验」相关的管理员群告警文案（MarkdownV2）。

跟 src/bot/notify_templates.py 是同一套规矩：
- 值是 URL / 包名 / 编号 → 代码实体（escape_code_entity），只转义 ` 和 \\
- 值是自由文本（项目名、提示语）→ escape_markdown_v2

单独成模块：notify_templates.py 已经贴着 200 行的上限，不再往里塞。
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from src.bot.templates import DISPLAY_TZ, escape_code_entity, escape_markdown_v2


def render_package_mismatch_alert(
    *,
    project_id: str,
    project_name: Optional[str],
    expected_package_name: Optional[str],
    request_package_name: Optional[str],
    apk_url: Optional[str],
    now: datetime,
) -> str:
    """对方打的包名跟项目登记的包名不一致（发管理员群，不发客户群）。"""
    name = escape_markdown_v2(project_name or "（未命名）")
    pid = escape_code_entity(project_id)
    expected = escape_code_entity(expected_package_name or "—")
    actual = escape_code_entity(request_package_name or "—")
    url = escape_code_entity(apk_url or "—")
    hint = escape_markdown_v2(
        "本条通知没有发到客户群，项目状态也没有改成「对方验收中」。"
        "请核对对方打出来的包是不是这个项目的。"
    )
    lines = [
        "⚠️ *通知包名不一致 — 未发送客户群*",
        f"▸ 项目：`{pid}` {name}",
        f"▸ 后台应有包名：`{expected}`",
        f"▸ 对方实际包名：`{actual}`",
        f"▸ APK 下载地址：`{url}`",
        "",
        hint,
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口",
    ]
    return "\n".join(lines)


def render_package_unverifiable_alert(
    *,
    project_id: str,
    project_name: Optional[str],
    request_package_name: Optional[str],
    apk_url: Optional[str],
    now: datetime,
) -> str:
    """后台项目表里没有包名 → 这次通知没法校验（已照既有流程发送）。"""
    name = escape_markdown_v2(project_name or "（未命名）")
    pid = escape_code_entity(project_id)
    actual = escape_code_entity(request_package_name or "—")
    url = escape_code_entity(apk_url or "—")
    hint = escape_markdown_v2(
        "后台项目表里没有填「包名」，这条通知没法校验包名，已按既有流程发到客户群。"
        "请把表里的包名补上，否则这个项目的包名校验一直是空的。"
    )
    lines = [
        "⚠️ *通知包名无法校验 — 已照常发送*",
        f"▸ 项目：`{pid}` {name}",
        "▸ 后台应有包名：`—`（表里没填）",
        f"▸ 对方实际包名：`{actual}`",
        f"▸ APK 下载地址：`{url}`",
        "",
        hint,
        "",
        f"— `{now.astimezone(DISPLAY_TZ).strftime('%m-%d %H:%M')}` 通知接口",
    ]
    return "\n".join(lines)
