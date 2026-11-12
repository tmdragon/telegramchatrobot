"""Telegram MarkdownV2 校验器（测试用）。

按 Telegram Bot API 的规则检查一段文本能不能用 parse_mode="MarkdownV2" 发出去：
https://core.telegram.org/bots/api#markdownv2-style

规则要点：
- 保留字符 ``_ * [ ] ( ) ~ ` > # + - = | { } . !`` 在代码/预格式化实体**之外**
  必须用 ``\\`` 转义。
- 代码实体（`` ` `` 包裹）内部只有 `` ` `` 和 ``\\`` 需要转义。
- 实体（``*粗体*`` 等）内部的保留字符**同样**要转义；只有定界符本身合法。

独立实现，不复用被测代码里的转义函数。
"""
from __future__ import annotations

RESERVED = set("_*[]()~`>#+-=|{}.!")


def _find_close(text: str, start: int, delim: str) -> int:
    """从 start 开始找未转义的 delim；找不到返回 -1。"""
    i = start
    n = len(text)
    while i < n:
        if text[i] == "\\":
            i += 2
            continue
        if text.startswith(delim, i):
            return i
        i += 1
    return -1


def _scan_code_body(body: str, errors: list[str], base: int) -> None:
    """代码实体/代码块内部：只有 ` 和 \\ 需要转义。

    反斜杠是转义符 —— ``\\` `` 是"已转义的反引号"，本身合法；
    裸的反斜杠（后面不跟可转义字符）才算违规。
    """
    j = 0
    n = len(body)
    while j < n:
        c = body[j]
        if c == "\\":
            j += 2  # 连下一个字符一起跳过
            continue
        if c == "`":
            errors.append(f"位置 {base + j}: 代码块内 '`' 未转义")
        j += 1


def _scan(text: str, errors: list[str], base: int = 0) -> None:
    """扫描一段文本，把违规写进 errors。"""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "\\":
            i += 2  # 转义字符，连下一个字符一起跳过
            continue
        if text.startswith("```", i):
            # 代码块（``` ... ```）：内部只有 ` 和 \ 需要转义
            end = _find_close(text, i + 3, "```")
            if end == -1:
                errors.append(f"位置 {base + i}: 代码块未闭合")
                return
            _scan_code_body(text[i + 3:end], errors, base + i + 3)
            i = end + 3
            continue
        if ch == "`":
            # 单反引号代码实体：内部只有 ` 和 \ 需要转义
            end = _find_close(text, i + 1, "`")
            if end == -1:
                errors.append(f"位置 {base + i}: 代码实体未闭合")
                return
            _scan_code_body(text[i + 1:end], errors, base + i + 1)
            i = end + 1
            continue
        if ch == "*":
            # 粗体：内部保留字符同样要转义
            end = _find_close(text, i + 1, "*")
            if end == -1:
                errors.append(f"位置 {base + i}: 粗体未闭合")
                return
            _scan(text[i + 1:end], errors, base + i + 1)
            i = end + 1
            continue
        if ch in RESERVED:
            errors.append(f"位置 {base + i}: 保留字符 {ch!r} 未转义")
        i += 1


def validate_markdown_v2(text: str) -> list[str]:
    """返回错误描述列表；空列表 = 合法。"""
    errors: list[str] = []
    _scan(text, errors)
    return errors
