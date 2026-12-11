"""逐字符敲命令：显式按住 Shift。

**为什么需要它**（2026-12-11 线上实测，战斧云 VPS-010）：

网页远程桌面不转发 ``keyboard.type()`` 里的 Shift 修饰——大写字母和所有需要 Shift 的
符号（``:`` ``?`` ``|`` ``$`` ``(`` ``)`` ``_`` ``+`` …）都被敲成「没按 Shift」的样子。
于是 worker 的 canary 命令::

    curl.exe -sS -o NUL -X POST -H 'X-Vps-Report-Token: <token>' '<url>'

在 VPS 上实际变成::

    curl.exe -ss -o nul -x post -h 'x-vps-report-token: <token>' '<url>'

curl 把 ``-h`` 当成帮助、``-x`` 当成代理，命令根本发不出去——后台一次 canary 都收不到，
任务落在 ``download_aab_on_vps`` 失败。``https://`` 里的冒号同样会被敲成 ``;``，
PowerShell 直接报 ``Invalid URI``。

**实测可行的做法**：把「连续一段都需要 Shift 的字符」合成一次 Shift 按住不放，段内逐个
敲键；段与段之间把 Shift 放开。单独一个需要 Shift 的字符（``https://`` 的冒号）也成立。
在 VPS-010 上实测三种敲法：

- 一次 Shift 按住整段：``echo a-ABCDEFGHIJ-nul-post`` 原样敲出；
- 每个字符单独按一次 Shift、间隔 0.5 秒：同样原样敲出，但慢很多；
- ``keyboard.type()``（原实现）：敲成 ``echo c-abcdefghij-nul-post``。

本模块只管「怎么把字符敲进去」，不判断命令是否执行成功（那是回传接口的事）。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)

# 不需要 Shift 的字符 → Playwright 键名（美式键盘布局）。
_PLAIN_KEYS = {
    " ": "Space", "-": "Minus", "=": "Equal", "[": "BracketLeft", "]": "BracketRight",
    "\\": "Backslash", ";": "Semicolon", "'": "Quote", ",": "Comma", ".": "Period",
    "/": "Slash", "`": "Backquote",
}

# 需要 Shift 的字符 → 同一个键名（Playwright 不会自己加 Shift，由我们显式按住）。
_SHIFTED_KEYS = {
    "~": "Backquote", "!": "Digit1", "@": "Digit2", "#": "Digit3", "$": "Digit4",
    "%": "Digit5", "^": "Digit6", "&": "Digit7", "*": "Digit8", "(": "Digit9",
    ")": "Digit0", "_": "Minus", "+": "Equal", "{": "BracketLeft", "}": "BracketRight",
    "|": "Backslash", ":": "Semicolon", '"': "Quote", "<": "Comma", ">": "Period",
    "?": "Slash",
}


def key_for(ch: str) -> tuple[str | None, bool]:
    """字符 → (Playwright 键名, 是否需要按住 Shift)。认不出来的字符返回 (None, False)。"""
    if ch.isascii() and ch.isalpha():
        return "Key" + ch.upper(), ch.isupper()
    if ch.isascii() and ch.isdigit():
        return "Digit" + ch, False
    if ch in _PLAIN_KEYS:
        return _PLAIN_KEYS[ch], False
    if ch in _SHIFTED_KEYS:
        return _SHIFTED_KEYS[ch], True
    return None, False


async def type_text(page: Any, text: str, *, gap: float = 0.12, hold: float = 0.2) -> None:
    """把 ``text`` 逐字符敲进 ``page``；需要 Shift 的连续字符合成一次按住。"""
    index = 0
    length = len(text)
    while index < length:
        code, need_shift = key_for(text[index])
        if code is None:
            # 认不出来的字符（中文、全角等）退回 Playwright 默认路径。
            await page.keyboard.type(text[index])
            index += 1
            continue
        if not need_shift:
            await page.keyboard.press(code)
            await asyncio.sleep(gap)
            index += 1
            continue
        await page.keyboard.down("Shift")
        await asyncio.sleep(hold)
        while index < length:
            next_code, next_shift = key_for(text[index])
            if next_code is None or not next_shift:
                break
            await page.keyboard.press(next_code)
            await asyncio.sleep(gap)
            index += 1
        await asyncio.sleep(hold)
        await page.keyboard.up("Shift")
        await asyncio.sleep(hold)