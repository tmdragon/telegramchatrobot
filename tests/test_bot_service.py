"""BotService 单元测试：用 AsyncMock 注入假 Application + Bot。

覆盖两阶段生命周期：init(token) → register_handlers(app) → start_polling()。
保留 start(token) 作为 backward-compat shim。
"""
from __future__ import annotations

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from src.bot.service import BotService


pytestmark = pytest.mark.asyncio


async def _cancel_polling(svc: BotService) -> None:
    """收掉 start_polling() 起的后台任务，避免测试结束时留下 pending task。"""
    task = svc._polling_task
    if task is None:
        return
    task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await task


def _fake_app_and_bot(*, me_username: str = "test_bot"):
    """构造 (Application, Bot) 双子 mock。getMe 返回 User-like 对象。"""
    bot = MagicMock()
    user = MagicMock()
    user.username = me_username
    user.id = 999
    bot.get_me = AsyncMock(return_value=user)
    bot.send_message = AsyncMock(return_value=MagicMock(message_id=1))

    app = MagicMock()
    app.bot = bot
    app.initialize = AsyncMock()
    app.start = AsyncMock()
    app.shutdown = AsyncMock()
    app.stop = AsyncMock()

    updater = MagicMock()
    updater.start_polling = AsyncMock()
    updater.stop_polling = AsyncMock()
    app.updater = updater

    return app, bot


# ---------- init() ----------

async def test_init_builds_app_and_validates_token():
    """init() 应只构造 Application + 验证 token，不触发 initialize/start/polling。"""
    svc = BotService()
    app, bot = _fake_app_and_bot(me_username="my_bot")
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.init("123:ABC")

    bot.get_me.assert_awaited_once()
    assert svc.username == "my_bot"
    # init() 不应触发 initialize / start / start_polling
    app.initialize.assert_not_awaited()
    app.start.assert_not_awaited()
    app.updater.start_polling.assert_not_awaited()


async def test_init_raises_on_invalid_token():
    """getMe 失败 → RuntimeError 向上抛；polling 必须没被触发。"""
    svc = BotService()
    app, bot = _fake_app_and_bot()
    bot.get_me = AsyncMock(side_effect=RuntimeError("Unauthorized"))
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        with pytest.raises(RuntimeError, match="Unauthorized"):
            await svc.init("BAD_TOKEN")
    app.initialize.assert_not_awaited()
    app.updater.start_polling.assert_not_awaited()


# ---------- start_polling() ----------

async def test_start_polling_initializes_and_starts():
    """start_polling() = initialize → start → 起我们自己的 polling 任务。

    刻意**不**用 PTB 自带的 `updater.start_polling()`：它在 NetworkError 之外的未知异常上
    会 raise 出去，被 asyncio 交给 uvicorn 后整个进程退出（实测崩了 5 次以上，
    见 src/bot/service.py 的模块 docstring）。
    """
    svc = BotService()
    app, bot = _fake_app_and_bot()
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.init("ok")
        await svc.start_polling()

    app.initialize.assert_awaited_once()
    app.start.assert_awaited_once()
    app.updater.start_polling.assert_not_awaited()
    assert svc._polling_task is not None
    assert not svc._polling_task.done()
    await _cancel_polling(svc)


async def test_own_polling_loop_fetches_and_processes_updates():
    """自有循环：get_updates → process_update，并记住 update_id 作为下一次的 offset。"""
    svc = BotService()
    app, bot = _fake_app_and_bot()
    update = MagicMock(update_id=7)
    calls: list[dict] = []

    async def _get_updates(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return [update]
        await asyncio.sleep(3600)  # 之后挂着，等测试 cancel
        return []

    bot.get_updates = AsyncMock(side_effect=_get_updates)
    app.process_update = AsyncMock()

    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.init("ok")
        await svc.start_polling()
        for _ in range(100):
            if bot.get_updates.await_count:
                break
            await asyncio.sleep(0.01)

    app.process_update.assert_awaited_once_with(update)
    assert svc._last_update_id == 7
    assert calls[0]["timeout"] == 10
    assert calls[0]["offset"] is None  # 还没有 update_id 时不带 offset
    await _cancel_polling(svc)


async def test_start_polling_requires_init():
    """未 init() 就 start_polling() → RuntimeError。"""
    svc = BotService()
    with pytest.raises(RuntimeError, match="init"):
        await svc.start_polling()


# ---------- start() backward-compat shim ----------

async def test_start_is_backward_compat_shim():
    """start(token) = init() + start_polling() 一气呵成。"""
    svc = BotService()
    app, bot = _fake_app_and_bot()
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.start("ok")

    bot.get_me.assert_awaited_once()
    app.initialize.assert_awaited_once()
    app.start.assert_awaited_once()
    app.updater.start_polling.assert_not_awaited()
    assert svc._polling_task is not None
    await _cancel_polling(svc)


# ---------- stop() ----------

async def test_stop_reverses_start_polling_order():
    """stop() 应反向关闭：stop_polling → app.stop → app.shutdown。"""
    svc = BotService()
    app, bot = _fake_app_and_bot()
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.init("ok")
        await svc.start_polling()

    await svc.stop()
    app.updater.stop_polling.assert_awaited_once()
    app.stop.assert_awaited_once()
    app.shutdown.assert_awaited_once()


# ---------- send_message() ----------

async def test_send_message_calls_bot():
    svc = BotService()
    app, bot = _fake_app_and_bot()
    with patch("src.bot.service.Application") as AppCls:
        builder = MagicMock()
        builder.token.return_value = builder
        builder.build.return_value = app
        AppCls.builder.return_value = builder
        await svc.init("ok")
        await svc.start_polling()

    await svc.send_message(123456, "hello")
    bot.send_message.assert_awaited_once()
    kwargs = bot.send_message.await_args.kwargs
    assert kwargs["chat_id"] == 123456
    assert kwargs["text"] == "hello"


# ---------- getters ----------

async def test_get_chat_id_hint_returns_none_before_any_update():
    svc = BotService()
    assert await svc.get_chat_id_hint() is None


async def test_username_none_before_start():
    svc = BotService()
    assert svc.username is None