from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Mapping
from src.models.review import ReviewTask


CHAT = "-100123"
NOW = datetime.now(timezone.utc)


def _context(args, chat_id=CHAT, admin_chat_id=777):
    return SimpleNamespace(
        args=args,
        bot_data={
            "admin_chat_id": admin_chat_id,
            "admin_broadcast_chats": ["-100999"],
            "mapping_repo": SimpleNamespace(load_all=lambda: [
                Mapping(project_id="PRJ-001", chat_id=CHAT, note="", enabled=True),
            ]),
        },
    )


def _update(chat_id=CHAT, user_id=12):
    message = SimpleNamespace(reply_text=AsyncMock())
    return SimpleNamespace(
        effective_chat=SimpleNamespace(id=chat_id),
        effective_user=SimpleNamespace(id=user_id),
        message=message,
    )


def _task(project_id="PRJ-001", task_id="task-123"):
    return ReviewTask(task_id, project_id, "vps-secret-id", "waiting_human", "telegram", NOW, NOW)


@pytest.mark.asyncio
async def test_customer_can_start_task_for_mapped_project_without_host():
    from src.bot.commands import review_prepare_cmd

    workflow = MagicMock()
    workflow.start_task.return_value = _task()
    context = _context(["PRJ-001"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_prepare_cmd(update, context)

    workflow.start_task.assert_called_once_with("PRJ-001", source="telegram")
    text = update.message.reply_text.await_args.args[0]
    assert "task-123" in text and "waiting_human" in text
    assert "vps-secret-id" not in text


@pytest.mark.asyncio
async def test_prepare_workflow_error_does_not_disclose_internal_detail():
    from src.bot.commands import review_prepare_cmd
    from src.web.review_workflow import ReviewWorkflowError

    workflow = MagicMock()
    workflow.start_task.side_effect = ReviewWorkflowError(
        409, "host=10.2.3.4 username=operator password=hunter2"
    )
    context = _context(["PRJ-001"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_prepare_cmd(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert "无法创建审核任务" in text
    assert "10.2.3.4" not in text
    assert "operator" not in text
    assert "hunter2" not in text


@pytest.mark.asyncio
async def test_prepare_whitespace_project_id_shows_usage():
    from src.bot.commands import review_prepare_cmd

    workflow = MagicMock()
    context = _context(["   "])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_prepare_cmd(update, context)

    workflow.start_task.assert_not_called()
    assert "/review_prepare" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_customer_cannot_start_unmapped_project():
    from src.bot.commands import review_prepare_cmd

    workflow = MagicMock()
    context = _context(["PRJ-OTHER"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_prepare_cmd(update, context)

    workflow.start_task.assert_not_called()
    assert "映射" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_admin_can_start_any_project():
    from src.bot.commands import review_prepare_cmd

    workflow = MagicMock()
    workflow.start_task.return_value = _task("PRJ-OTHER")
    context = _context(["PRJ-OTHER"])
    context.bot_data["review_workflow"] = workflow
    update = _update(chat_id=777, user_id=777)

    await review_prepare_cmd(update, context)

    workflow.start_task.assert_called_once_with("PRJ-OTHER", source="telegram")


@pytest.mark.asyncio
async def test_prepare_without_argument_shows_usage():
    from src.bot.commands import review_prepare_cmd

    context = _context([])
    context.bot_data["review_workflow"] = MagicMock()
    update = _update()

    await review_prepare_cmd(update, context)

    assert "/review_prepare" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_customer_cannot_query_task_for_unmapped_project():
    from src.bot.commands import review_status_cmd

    workflow = MagicMock()
    workflow.get_task.return_value = _task("PRJ-OTHER")
    context = _context(["task-123"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_status_cmd(update, context)

    assert "无权" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_customer_can_query_task_for_mapped_project():
    from src.bot.commands import review_status_cmd

    workflow = MagicMock()
    workflow.get_task.return_value = _task()
    context = _context(["task-123"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_status_cmd(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert "task-123" in text and "waiting_human" in text
    assert "vps-secret-id" not in text


@pytest.mark.asyncio
async def test_review_command_no_args_show_safe_usage():
    from src.bot.commands import review_status_cmd

    context = _context([])
    context.bot_data["review_workflow"] = MagicMock()
    update = _update()

    await review_status_cmd(update, context)

    assert "/review_status" in update.message.reply_text.await_args.args[0]


@pytest.mark.asyncio
async def test_review_prepare_unexpected_workflow_error_gets_safe_reply():
    from src.bot.commands import review_prepare_cmd

    workflow = MagicMock()
    workflow.start_task.side_effect = RuntimeError("database password=secret")
    context = _context(["PRJ-001"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_prepare_cmd(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert text == "审核任务暂时无法处理，请稍后重试并联系管理员。"
    assert "secret" not in text


@pytest.mark.asyncio
async def test_review_status_unexpected_workflow_error_gets_safe_reply():
    from src.bot.commands import review_status_cmd

    workflow = MagicMock()
    workflow.get_task.side_effect = RuntimeError("database password=secret")
    context = _context(["task-123"])
    context.bot_data["review_workflow"] = workflow
    update = _update()

    await review_status_cmd(update, context)

    text = update.message.reply_text.await_args.args[0]
    assert text == "审核任务暂时无法处理，请稍后重试并联系管理员。"
    assert "secret" not in text


@pytest.mark.asyncio
async def test_review_workflow_uses_production_cache_in_telegram_wiring():
    from src.web.app import create_app
    from src.web.cache import ProjectCache

    cfg = MagicMock()
    cfg.telegram_bot_token = "test-token"
    cfg.spreadsheets = []
    bot = MagicMock()
    bot.init = AsyncMock()
    bot.start_polling = AsyncMock()
    bot.stop = AsyncMock()
    bot._app.bot_data = {}
    bot._app.add_handler = MagicMock()
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock(), bot_service=bot)
    production_cache = ProjectCache()
    app.state.cache = production_cache

    with TestClient(app):
        assert bot._app.bot_data["review_workflow"].cache is production_cache


def test_register_handlers_injects_review_workflow_and_registers_commands():
    from src.bot.commands import register_handlers

    app = MagicMock()
    app.bot_data = {}
    workflow = MagicMock()
    register_handlers(
        app,
        admin_chat_id=777,
        cache=MagicMock(),
        broadcast_svc=MagicMock(),
        bot_service=MagicMock(),
        store=MagicMock(),
        review_workflow=workflow,
    )

    assert app.bot_data["review_workflow"] is workflow
    names = [handler.commands for call in app.add_handler.call_args_list
             for handler in call.args[:1] if hasattr(handler, "commands")]
    registered = set().union(*names)
    assert "review_prepare" in registered
    assert "review_status" in registered
