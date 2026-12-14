"""POST /api/projects 全链路：管理群恰好 1 条新建通知、客户群恰好 1 条 ORDERED 播报。

用户 2026-12-14 的两条要求在这里合起来验：
- 新建订单 → 管理群单独一条通知（没选客户群也要发）；
- 状态变更播报 → 管理群和客户群都发，但新建这一次管理群只收一条（由新建通知承担）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from src.bot import admin_copy
from src.bot.broadcast import BroadcastSvc
from src.bot.new_order_notify import STATUS_CODE_NEW_ORDER
from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.store.db import Store
from src.web import broadcast_dedup
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue

ADMIN_CHAT = "-1004465951132"
CUSTOMER_CHAT = "-5536841954"
ADMIN_ID = 42
PID = "MD-2100867"


class _Refresher:
    def __init__(self) -> None:
        self.pending_changes = ChangeQueue()

    def note_status_change(self, project) -> None:
        self.pending_changes.add(project)


class _MappingRepo:
    def __init__(self) -> None:
        self.rows: list[Mapping] = []

    def load_all(self) -> list[Mapping]:
        return list(self.rows)

    def upsert(self, mapping: Mapping) -> None:
        self.rows = [
            m for m in self.rows
            if not (m.project_id == mapping.project_id and m.chat_id == mapping.chat_id)
        ]
        self.rows.append(mapping)


def _client(tmp_path, *, with_mapping: bool, enabled: bool):
    admin_copy.reset()
    broadcast_dedup.reset()

    new_p = Project(
        project_id=PID, project_name="Master Rummy Vip",
        package_name="com.ndysn.amtd.rummy",
        status=StatusCode.ORDERED, status_raw="已下单",
        status_changed_at=datetime.now(timezone.utc), sheets=[],
    )
    sheet_repo = MagicMock()
    sheet_repo.find_row_by_project_id.return_value = None
    sheet_repo.fetch_all = MagicMock(return_value=[new_p])

    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表", role="master")]
    cfg.get_spreadsheet_by_role = lambda role: None

    store = Store(tmp_path / "create.db")
    store.init_schema()
    mapping_repo = _MappingRepo()

    app = create_app(cfg, store, sheet_repo, mapping_repo, bot_service=None)
    bot = MagicMock()
    bot.send_message = AsyncMock()
    app.state.bot_service = bot
    app.state.cache = ProjectCache()          # 建之前 cache 里没有这个项目（否则 409）
    app.state.admin_broadcast_chats = [ADMIN_CHAT]
    app.state.admin_status_copy_enabled = enabled
    app.state.refresher = _Refresher()
    app.state.broadcast_svc = BroadcastSvc(
        bot, mapping_repo, store, app.state.cache, ADMIN_ID,
        admin_broadcast_chats=[ADMIN_CHAT],
        retry_delays=(0, 0, 0),
        admin_status_copy_enabled=enabled,
    )

    body = {
        "project_id": PID,
        "project_name": "Master Rummy Vip",
        "package_name": "com.ndysn.amtd.rummy",
    }
    if with_mapping:
        body["mapping"] = {"chat_id": int(CUSTOMER_CHAT), "note": "客户A"}
    return TestClient(app), body, app, bot, store


def _sent(bot) -> list[tuple[str, str]]:
    return [(str(c.args[0]), c.args[1]) for c in bot.send_message.await_args_list]


def _rows(store: Store) -> list[tuple[str, str, int]]:
    with store._conn() as conn:
        return [
            (r["chat_id"], r["status_code"], r["success"])
            for r in conn.execute(
                "SELECT chat_id, status_code, success FROM broadcast_log ORDER BY id"
            ).fetchall()
        ]


def test_create_project_admin_gets_exactly_one_new_order_notice(tmp_path):
    client, body, _app, bot, store = _client(tmp_path, with_mapping=True, enabled=True)

    r = client.post("/api/projects", json=body)

    assert r.status_code == 200
    sent = _sent(bot)
    admin_msgs = [text for chat, text in sent if chat == ADMIN_CHAT]
    customer_msgs = [text for chat, text in sent if chat == CUSTOMER_CHAT]
    assert len(admin_msgs) == 1                       # 管理群恰好一条
    assert "新建订单" in admin_msgs[0]
    assert len(customer_msgs) == 1                    # 客户群照旧一条 ORDERED
    assert "新建订单" not in customer_msgs[0]
    assert _rows(store) == [
        (ADMIN_CHAT, STATUS_CODE_NEW_ORDER, 1),
        (CUSTOMER_CHAT, "ORDERED", 1),
    ]


def test_create_project_without_mapping_still_notifies_admin(tmp_path):
    client, body, _app, bot, _store = _client(tmp_path, with_mapping=False, enabled=True)

    r = client.post("/api/projects", json=body)

    assert r.status_code == 200
    sent = _sent(bot)
    assert [chat for chat, _ in sent] == [ADMIN_CHAT]   # 没选客户群也通知管理群
    assert "新建订单" in sent[0][1]
    assert "未关联" in sent[0][1]


def test_create_project_switch_off_matches_today(tmp_path):
    client, body, _app, bot, _store = _client(tmp_path, with_mapping=True, enabled=False)

    r = client.post("/api/projects", json=body)

    assert r.status_code == 200
    sent = _sent(bot)
    assert [chat for chat, _ in sent] == [CUSTOMER_CHAT]   # 只有客户群，与今天一致
