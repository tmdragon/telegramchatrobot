"""BotService 的发送扩展：MarkdownV2 被拒收时的纯文本兜底。

单独成模块：service.py 已经贴着 200 行上限，不再往里塞。
BotService 通过继承本 mixin 拿到这些方法（见 src/bot/service.py）。
"""
from __future__ import annotations

import logging
from typing import Optional

from telegram.error import BadRequest

log = logging.getLogger(__name__)

# Telegram 拒收 MarkdownV2 时的典型报错片段（大小写不敏感匹配）。
# 只在这些情况下才降级重发；403/404/429 之类的错误原样上抛，别做无谓重试。
_PARSE_ERROR_MARKERS = (
    "can't parse entities",
    "cant parse entities",
    "can't find end of",
    "unsupported start tag",
    "unclosed",
)


def is_parse_error(exc: BaseException) -> bool:
    """这个异常是不是"MarkdownV2 解析失败被 Telegram 拒收"。"""
    if not isinstance(exc, BadRequest):
        return False
    msg = str(exc).lower()
    return any(marker in msg for marker in _PARSE_ERROR_MARKERS)


def plain_fallback_text(text: str) -> str:
    """把 MarkdownV2 文本降级成纯文本：去掉转义反斜杠。

    不追求好看，只保证"客户一定收得到"。反引号 / 星号会原样留在文本里，
    但没有 parse_mode 就不会被解析成实体，也不会整条被拒收。
    """
    return (text or "").replace("\\", "")


class ServiceExtMixin:
    """依赖 ``self._app`` 与 ``self.send_message``（由 BotService 提供）。"""

    async def send_message_resilient(
        self, chat_id, text: str, *, plain_text: Optional[str] = None
    ) -> bool:
        """按 MarkdownV2 发；**只有**被解析错误拒收时才改发纯文本。

        Returns:
            bool —— 是否走了纯文本兜底（True = 客户收到的是降级版本，需要告警）。

        Raises:
            原始异常（非解析错误），或兜底发送本身的异常 —— 调用方据此记失败。
        """
        try:
            await self.send_message(chat_id, text)
            return False
        except Exception as exc:  # noqa: BLE001 —— 只在解析错误时吞
            if not is_parse_error(exc):
                raise
            log.error(
                "markdown rejected by telegram, sending plain text instead (chat=%s): %s",
                chat_id, exc,
            )
        fallback = plain_text if plain_text is not None else plain_fallback_text(text)
        await self._send_plain(chat_id, fallback)
        return True

    async def _send_plain(self, chat_id, text: str) -> None:
        """不带 parse_mode 发一条纯文本。"""
        if self._app is None:
            raise RuntimeError("BotService not started")
        await self._app.bot.send_message(chat_id=chat_id, text=text)
