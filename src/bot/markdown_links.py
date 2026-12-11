"""MarkdownV2 行内链接的转义与渲染（通知消息里的 APK 下载地址用）。

Telegram MarkdownV2 规则（https://core.telegram.org/bots/api#markdownv2-style）：

- 行内链接写成 ``[文字](URL)``。
- **URL 部分**只需要转义 ``\\`` 和 ``)``；其余保留字符在 URL 里是合法的。
- **文字部分**跟普通文本一样：全部保留字符都要转义，而且反斜杠本身必须先转义
  ——``escape_markdown_v2`` 不转义反斜杠，值里带 ``\\`` 时会产出 ``\\b`` 这种非法转义。
- 转义符后面只能跟 ASCII 1..126 的字符；跟中文/emoji 会被 Telegram 判成非法转义。

设计取向：**宁可不做链接，也不赌解析器**。URL 不是 http(s) 绝对地址、或含空白 /
控制字符 / 非 ASCII 时，一律退回代码实体（与改动前的行为一致），保证消息一定能发出去。

单独成模块：notify_templates.py 已经贴着 200 行上限。
"""
from __future__ import annotations

import re

from src.bot.templates import escape_code_entity, escape_markdown_v2

# 只认 http(s) 绝对地址，且必须是可打印 ASCII（不含空格、控制字符、非 ASCII）。
# 命中才做成行内链接；否则退回代码实体。
_LINKABLE_URL = re.compile(r"^https?://[\x21-\x7e]+$", re.IGNORECASE)

# 行内链接会把 URL 写两遍（可见文字 + 目标），过长的 URL 会把整条消息撑过
# Telegram 的 4096 字符上限 → 整条被拒收。超过这个长度就不做链接。
MAX_LINK_URL_LEN = 1000


def escape_link_url(url: str) -> str:
    """行内链接 URL 部分：只转义 ``\\`` 和 ``)``（Telegram 文档规定的全部要求）。"""
    return (url or "").replace("\\", "\\\\").replace(")", "\\)")


def escape_link_text(text: str) -> str:
    """行内链接可见文字：先转义反斜杠本身，再转义全部保留字符。"""
    return escape_markdown_v2((text or "").replace("\\", "\\\\"))


def is_linkable_url(url: str | None) -> bool:
    """这个值能不能安全地做成可点击链接。"""
    if not url:
        return False
    return bool(_LINKABLE_URL.match(url.strip()))


def render_url_value(
    url: str | None, *, placeholder: str = "—", max_len: int = MAX_LINK_URL_LEN
) -> str:
    """渲染一个"URL 字段"的值部分。

    - 空值 → 代码实体占位（与改动前一致）。
    - 不可安全成链 → 代码实体（与改动前一致，绝不发不出去）。
    - 可成链 → ``[转义后的可见 URL](转义后的目标 URL)``，可见即可点。
    """
    raw = (url or "").strip()
    if not raw:
        return f"`{escape_code_entity(placeholder)}`"
    if not is_linkable_url(raw) or len(raw) > max_len:
        return f"`{escape_code_entity(raw)}`"
    return f"[{escape_link_text(raw)}]({escape_link_url(raw)})"
