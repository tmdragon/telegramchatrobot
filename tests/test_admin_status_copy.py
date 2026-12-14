"""管理群副本 + 新建订单通知（用户 2026-12-14「状态变更播报还是都播报」）。

覆盖两条状态播报路径 + 新建通知：

- ``BroadcastSvc.broadcast_project``：开关开 → 客户群 + 管理群各一条；开关关 → 只有客户群
- ``status_broadcast.broadcast_status_change``：同上（第二条路径）
- 无客户群映射：现有「无客户群映射」语义不变（no_targets / 只记日志），管理群副本照发
- 管理群副本：不进 sent_chats、不触发投放信息、不污染客户群映射 last_error、失败不重试只留痕
- 新建通知：同一 project_id 只发一条；开关关不发；文案 MarkdownV2 转义
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot import admin_copy
from src.bot.broadcast import BroadcastSvc
from src.bot.new_order_notify import (
    STATUS_CODE_NEW_ORDER,
    render_new_order_text,
    send_new_order_notification,
)
from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.store.db import Store
from src.web import broadcast_dedup, status_broadcast
from src.web.cache import ProjectCache

pytestmark = pytest.mark.asyncio

ADMIN_CHAT = "-1004465951132"
CUSTOMER_CHAT = "-5536841954"
ADMIN_ID = 42
PID = "MD-2100867"


@pytest.fixture(autouse=True)
def _clean_registries():
    admin_copy.reset()
    broadcast_dedup.reset()
    yield
    admin_copy.reset()
    broadcast_dedup.reset()


def _project(pid: str = PID, status=StatusCode.MAKING) -> Project:
    now = datetime(2026, 12, 14, 10, 0, tzinfo=timezone.utc)
    return Project(
        project_id=pid,
        project_name="Master Rummy Vip",
        package_name="com.ndysn.amtd.rummy",
        status=status,
        status_raw="制作中",
        status_changed_at=now,
        sheets=[],
    )


def _mapping(pid: str = PID, chat_id: str = CUSTOMER_CHAT, enabled: bool = True) -> Mapping:
    return Mapping(project_id=pid, chat_id=chat_id, note="", enabled=enabled)


def _svc(tmp_path, *, enabled_flag: bool, mappings: list[Mapping], send_side_effect=None):
    bot = MagicMock()
    bot.send_message = AsyncMock(side_effect=send_side_effect)
    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=mappings)
    store = Store(tmp_path / "t.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    svc = BroadcastSvc(
        bot, mapping_repo, store, cache, ADMIN_ID,
        admin_broadcast_chats=[ADMIN_CHAT],
        retry_delays=(0, 0, 0),
        admin_status_copy_enabled=enabled_flag,
    )
    return svc, bot, store


def _sent_chats(bot) -> list[str]:
    return [str(c.args[0]) for c in bot.send_message.await_args_list]


def _broadcast_rows(store: Store) -> list[tuple[str, str, int]]:
    with store._conn() as conn:
        return [
            (r["chat_id"], r["status_code"], r["success"])
            for r in conn.execute(
                "SELECT chat_id, status_code, success FROM broadcast_log ORDER BY id"
            ).fetchall()
        ]


# ---------- BroadcastSvc.broadcast_project ----------

async def test_project_broadcast_copies_to_admin_when_enabled(tmp_path):
    svc, bot, _ = _svc(tmp_path, enabled_flag=True, mappings=[_mapping()])
    publish = AsyncMock()
    svc.publish_info_svc = publish

    result = await svc.broadcast_project(_project())

    assert result["sent"] == 1
    assert result["failed"] == 0
    assert result["admin_copied"] == 1
    assert sorted(_sent_chats(bot)) == sorted([CUSTOMER_CHAT, ADMIN_CHAT])
    # 管理群不进 sent_chats → 自动发投放信息只会拿到客户群
    assert result["sent_chats"] == [CUSTOMER_CHAT]
    assert publish.after_published_broadcast.await_args.kwargs["sent_chats"] == [CUSTOMER_CHAT]


async def test_project_broadcast_admin_copy_off_by_default(tmp_path):
    svc, bot, _ = _svc(tmp_path, enabled_flag=False, mappings=[_mapping()])

    result = await svc.broadcast_project(_project())

    assert result["sent"] == 1
    assert result.get("admin_copied", 0) == 0
    assert _sent_chats(bot) == [CUSTOMER_CHAT]  # 与今天完全一致


async def test_admin_copy_sent_once_across_requeue_rounds(tmp_path):
    """同一条变化被重试多轮（无客户群映射 → no_targets 重排队）时，管理群只收一条。"""
    svc, bot, _ = _svc(tmp_path, enabled_flag=True, mappings=[])

    first = await svc.broadcast_project(_project())
    second = await svc.broadcast_project(_project())
    third = await svc.broadcast_project(_project())

    # 现有语义不变：没有客户群映射 → no_targets（上层据此重试 / 放弃并留痕告警）
    assert first["no_targets"] is True
    assert second["no_targets"] is True
    assert third["no_targets"] is True
    assert _sent_chats(bot) == [ADMIN_CHAT]  # 管理群副本照发，且只发一条


async def test_admin_copy_failure_does_not_block_customer_broadcast(tmp_path, monkeypatch):
    async def _send(chat_id, text):
        if str(chat_id) == ADMIN_CHAT:
            raise RuntimeError("telegram down")

    svc, bot, store = _svc(
        tmp_path, enabled_flag=True, mappings=[_mapping()], send_side_effect=_send,
    )
    import src.bot.notifications as notifications

    notify = AsyncMock()
    monkeypatch.setattr(notifications, "notify_admin", notify, raising=True)

    result = await svc.broadcast_project(_project())

    assert result["sent"] == 1          # 客户群照发
    assert result["failed"] == 0        # 管理群失败不计入 failed
    assert result["admin_copied"] == 0
    notify.assert_not_awaited()         # 不触发管理员告警
    assert (ADMIN_CHAT, "MAKING", 0) in _broadcast_rows(store)   # 失败只留痕
    assert svc.mapping_repo.load_all()[0].last_error is None    # 客户群映射不被污染


async def test_admin_copy_does_not_touch_customer_mapping_last_error(tmp_path):
    mapping = _mapping()
    svc, _bot, _store = _svc(tmp_path, enabled_flag=True, mappings=[mapping])

    await svc.broadcast_project(_project())

    assert mapping.last_error is None


# ---------- status_broadcast.broadcast_status_change（第二条路径） ----------

def _app(*, enabled: bool, mappings: list[Mapping], send_side_effect=None):
    app = MagicMock()
    state = MagicMock()
    app.state = state
    state.bot_service = MagicMock()
    state.bot_service.send_message = AsyncMock(side_effect=send_side_effect)
    state.mapping_repo = MagicMock()
    state.mapping_repo.load_all = MagicMock(return_value=mappings)
    state.store = None
    state.admin_broadcast_chats = [ADMIN_CHAT]
    state.admin_status_copy_enabled = enabled
    state.broadcast_cfg = None
    return app


async def test_status_change_copies_to_admin_when_enabled():
    app = _app(enabled=True, mappings=[_mapping()])

    result = await status_broadcast.broadcast_status_change(
        app, project_id=PID, project_name="Master Rummy Vip", new_status="对方验收中",
    )

    assert result["sent"] == 1
    assert result["admin_copied"] == 1
    assert sorted(_sent_chats(app.state.bot_service)) == sorted([CUSTOMER_CHAT, ADMIN_CHAT])


async def test_status_change_admin_copy_off_by_default():
    app = _app(enabled=False, mappings=[_mapping()])

    result = await status_broadcast.broadcast_status_change(
        app, project_id=PID, project_name="Master Rummy Vip", new_status="对方验收中",
    )

    assert result["sent"] == 1
    assert _sent_chats(app.state.bot_service) == [CUSTOMER_CHAT]


async def test_status_change_without_customer_mapping_still_copies_to_admin():
    app = _app(enabled=True, mappings=[])

    result = await status_broadcast.broadcast_status_change(
        app, project_id=PID, project_name="Master Rummy Vip", new_status="对方验收中",
    )

    # 现有行为不变：没有客户群 → sent=0、不告警；管理群副本照发
    assert result["sent"] == 0
    assert result["failed"] == 0
    assert _sent_chats(app.state.bot_service) == [ADMIN_CHAT]


async def test_status_change_admin_failure_does_not_alert(monkeypatch):
    async def _send(chat_id, text):
        if str(chat_id) == ADMIN_CHAT:
            raise RuntimeError("telegram down")

    app = _app(enabled=True, mappings=[_mapping()], send_side_effect=_send)
    alert = AsyncMock()
    monkeypatch.setattr(status_broadcast, "_alert_admin", alert, raising=True)

    result = await status_broadcast.broadcast_status_change(
        app, project_id=PID, project_name="x", new_status="对方验收中",
    )

    assert result["sent"] == 1
    assert result["failed"] == 0
    assert result["admin_copied"] == 0
    alert.assert_not_awaited()


# ---------- 新建订单通知 ----------

async def test_new_order_notify_sends_once_per_project(tmp_path):
    store = Store(tmp_path / "n.db")
    store.init_schema()
    app = _app(enabled=True, mappings=[])
    app.state.store = store

    first = await send_new_order_notification(
        app, project_id=PID, project_name="Master Rummy Vip",
        package_name="com.ndysn.amtd.rummy", status="已下单",
        chat_id=CUSTOMER_CHAT, note="客户A",
    )
    second = await send_new_order_notification(
        app, project_id=PID, project_name="Master Rummy Vip",
        package_name="com.ndysn.amtd.rummy", status="已下单",
        chat_id=CUSTOMER_CHAT, note="客户A",
    )

    assert first["sent"] == 1
    assert second["skipped"] == "duplicate"
    assert _sent_chats(app.state.bot_service) == [ADMIN_CHAT]
    assert _broadcast_rows(store) == [(ADMIN_CHAT, STATUS_CODE_NEW_ORDER, 1)]


async def test_new_order_notify_disabled_sends_nothing():
    app = _app(enabled=False, mappings=[])

    result = await send_new_order_notification(app, project_id=PID, status="已下单")

    assert result["skipped"] == "disabled"
    app.state.bot_service.send_message.assert_not_awaited()


async def test_new_order_notify_without_customer_group_still_sends():
    app = _app(enabled=True, mappings=[])

    result = await send_new_order_notification(
        app, project_id=PID, project_name="Master Rummy Vip", status="已下单",
    )

    assert result["sent"] == 1
    text = app.state.bot_service.send_message.await_args_list[0].args[1]
    assert "未关联" in text


async def test_new_order_notify_marks_admin_copy_covered():
    """新建通知承担管理群那一份：随后的 ORDERED 状态播报不再补副本。"""
    app = _app(enabled=True, mappings=[_mapping()])

    await send_new_order_notification(app, project_id=PID, status="已下单")
    result = await status_broadcast.broadcast_status_change(
        app, project_id=PID, project_name="Master Rummy Vip", new_status="已下单",
    )

    assert result["sent"] == 1
    assert result.get("admin_copied", 0) == 0
    assert _sent_chats(app.state.bot_service).count(ADMIN_CHAT) == 1   # 只收一条


async def test_new_order_notify_failure_never_raises():
    async def _boom(chat_id, text):
        raise RuntimeError("telegram down")

    app = _app(enabled=True, mappings=[], send_side_effect=_boom)

    result = await send_new_order_notification(app, project_id=PID, status="已下单")

    assert result["sent"] == 0
    assert result["failed"] == 1


# ---------- 文案 / MarkdownV2 转义 ----------

_MD2_RESERVED = set("_*[]()~`>#+-=|{}.!")


def _unescaped_reserved_outside_entities(text: str) -> list[str]:
    """代码实体（`...`）里的保留字符合法；实体外除 ``*``（粗体定界）外必须全部转义。"""
    bad: list[str] = []
    in_code = False
    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\\":
            i += 2
            continue
        if ch == "`":
            in_code = not in_code
            i += 1
            continue
        if in_code:
            i += 1
            continue
        if ch == "*":          # 粗体定界符：*新建订单*
            i += 1
            continue
        if ch in _MD2_RESERVED:
            bad.append(ch)
        i += 1
    return bad


def test_render_new_order_text_is_markdown_v2_safe():
    text = render_new_order_text(
        project_id="MD-2100867",
        project_name="Master Rummy Vip (v2.0)",
        package_name="com.ndysn.amtd.rummy",
        status="已下单",
        chat_id="-5536841954",
        note="客户A-1",
        a_package="v1.0.3",
        open_service_url="https://gp.example.com/open?id=1",
        adjust_key="adj-123",
    )

    assert _unescaped_reserved_outside_entities(text) == []
    # 编号 / 包名 / 群号在代码实体里，原样可读（不显示反斜杠）
    assert "`MD-2100867`" in text
    assert "`com.ndysn.amtd.rummy`" in text
    assert "`-5536841954`" in text
    for label in ("编号", "名称", "包名", "状态", "客户群"):
        assert label in text


def test_render_new_order_text_omits_empty_optional_fields():
    text = render_new_order_text(project_id=PID, status="已下单")

    assert "A 包" not in text
    assert "开服地址" not in text
    assert "Adjust Key" not in text
    assert _unescaped_reserved_outside_entities(text) == []
