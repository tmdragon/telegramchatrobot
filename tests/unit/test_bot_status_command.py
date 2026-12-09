"""群指令「测试通过 <项目编号>」：把项目状态改成「等待提审」。

全部用 mock：不发任何真实 Telegram 消息、不碰真实表格。

锁住的场景：
1. 非 admin 发的指令被忽略，且**没有任何消息**（不回执、不提示）；
2. admin 在 A 群改 A 群的项目 → 成功 + 同群回执（编号 / 原状态 / 新状态）+ 写审计;
3. admin 在 A 群改 B 群的项目 → 拒绝，并回一句「不在本群」;
4. 写状态失败 → 告警管理员、状态不变、不假装成功;
5. 写完后下一轮 refresh 不再把它当变化 → 不会重复播报。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.bot.status_command import SHEET_VALUE, TARGET_STATUS
from src.bot.status_command import test_pass_cmd as handle_test_pass
from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue
from src.web.refresher import BackgroundRefresher

ADMIN_ID = 7486893080
GROUP_A = "-5441942922"
GROUP_B = "-5536841954"
PID = "AAW-0387"


def _project(pid: str = PID, status: StatusCode = StatusCode.CLIENT_REVIEW) -> Project:
    return Project(
        project_id=pid, project_name="Master Rummy Max", status=status,
        status_raw="对方验收中",
        status_changed_at=datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc),
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="工作表1",
            fields=[
                Field(name="项目编号", value=pid, column_index=1, row_index=7,
                      recognized_as="project_id"),
                Field(name="状态", value="对方验收中", column_index=6, row_index=7,
                      recognized_as="status"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


class _Message:
    def __init__(self, text: str):
        self.text = text
        self.replies: list[str] = []

    async def reply_text(self, text, **kw):
        self.replies.append(text)


class _Update:
    def __init__(self, *, text: str, user_id: int, chat_id: str):
        self.message = _Message(text)
        self.effective_user = SimpleNamespace(id=user_id)
        self.effective_chat = SimpleNamespace(id=int(chat_id))


class _MappingRepo:
    def __init__(self, mappings):
        self._mappings = mappings

    def load_all(self):
        return list(self._mappings)


class _SheetRepo:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple] = []

    def update_cell(self, spreadsheet_id, worksheet_name, row, col, new_value):
        self.calls.append((spreadsheet_id, worksheet_name, row, col, new_value))
        if self.fail:
            raise RuntimeError("gspread 502")
        return new_value


class _Store:
    def __init__(self):
        self.audits: list = []
        self.statuses: list[tuple] = []
        self.states: list[tuple] = []

    def record_status(self, project_id, code, at):
        self.statuses.append((project_id, code))

    def upsert_project_state(self, project_id, code, at, **kw):
        self.states.append((project_id, code))

    def append_review_audit(self, audit):
        self.audits.append(audit)


class _Bot:
    def __init__(self):
        self.alerts: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, **kw):
        self.alerts.append((str(chat_id), text))


def _context(*, mappings, sheet_repo=None, store=None, refresher=None, cache=None):
    bot_data = {
        "admin_chat_id": ADMIN_ID,
        "cache": cache or _cache_with(_project()),
        "store": store or _Store(),
        "mapping_repo": _MappingRepo(mappings),
        "sheet_repo": sheet_repo or _SheetRepo(),
        "bot_service": _Bot(),
        "refresher": refresher,
    }
    return SimpleNamespace(bot_data=bot_data)


def _cache_with(project: Project) -> ProjectCache:
    cache = ProjectCache()
    cache.replace([project])
    return cache


def _mapping(pid: str, chat_id: str) -> Mapping:
    return Mapping(project_id=pid, chat_id=chat_id, note="", enabled=True)


# ---------- 1. 非 admin：完全忽略 ----------

@pytest.mark.asyncio
async def test_non_admin_message_is_ignored_without_any_reply():
    update = _Update(text=f"测试通过 {PID}", user_id=12345, chat_id=GROUP_A)
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo)

    await handle_test_pass(update, context)

    assert update.message.replies == []          # 不回执、不提示
    assert sheet_repo.calls == []               # 也没碰表格
    assert context.bot_data["bot_service"].alerts == []


# ---------- 2. admin 改本群项目：成功 + 回执 + 审计 ----------

@pytest.mark.asyncio
async def test_admin_in_group_a_changes_group_a_project_and_gets_receipt():
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=store, cache=cache)
    update = _Update(text=f"测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    # 写表格：走的是后台那套 update_cell（spreadsheet_id / sheet / row / col / 新值）
    assert sheet_repo.calls == [("ss1", "工作表1", 7, 6, SHEET_VALUE)]
    # 状态真的变了
    assert project.status is TARGET_STATUS
    assert project.status_raw == SHEET_VALUE
    assert ("AAW-0387", "WAITING_SUBMIT") in store.states
    # 同群回执：编号 + 原状态 + 新状态
    assert len(update.message.replies) == 1
    reply = update.message.replies[0]
    assert PID in reply and "对方验收中" in reply and SHEET_VALUE in reply
    # 审计：谁 / 群 / 项目 / 原状态 → 新状态 / 时间
    assert len(store.audits) == 1
    audit = store.audits[0]
    assert audit.actor_id == str(ADMIN_ID)
    assert audit.action == "bot_status_change"
    assert audit.before == "对方验收中"
    assert f"chat={GROUP_A}" in audit.after and "WAITING_SUBMIT" in audit.after
    assert audit.task_id == f"bot:{PID}"
    # 没有告警
    assert context.bot_data["bot_service"].alerts == []


# ---------- 3. 跨群：拒绝 ----------

@pytest.mark.asyncio
async def test_admin_in_group_a_cannot_change_group_b_project():
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_B)], sheet_repo=sheet_repo)
    update = _Update(text=f"测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []                      # 没写表格
    assert len(update.message.replies) == 1
    assert "不在本群" in update.message.replies[0]
    assert context.bot_data["store"].audits == []      # 没写审计


# ---------- 4. 写失败：告警 + 状态不变 ----------

@pytest.mark.asyncio
async def test_write_failure_alerts_admin_and_keeps_status():
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    context = _context(mappings=[_mapping(PID, GROUP_A)],
                       sheet_repo=_SheetRepo(fail=True), store=store, cache=cache)
    update = _Update(text=f"测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert project.status is StatusCode.CLIENT_REVIEW     # 状态没被改掉
    assert store.states == [] and store.audits == []     # 没落库、没审计
    assert len(update.message.replies) == 1
    assert "失败" in update.message.replies[0] and "未改动" in update.message.replies[0]
    alerts = context.bot_data["bot_service"].alerts
    assert len(alerts) == 1 and alerts[0][0] == str(ADMIN_ID)   # 告警发管理员私聊


# ---------- 5. 写完不重复播报 ----------

@pytest.mark.asyncio
async def test_next_refresh_does_not_detect_the_change_again():
    project = _project()
    cache = _cache_with(project)

    # 真实 refresher：写完之后再跑一次 refresh，diff 必须为空
    refresher = BackgroundRefresher(
        MagicMock(), _MappingRepo([]), _Store(), MagicMock(), cache,
    )
    refresher._previous = {PID: _project()}          # 重启后的基线
    refresher._initialized = True
    context = _context(mappings=[_mapping(PID, GROUP_A)], cache=cache, refresher=refresher)
    update = _Update(text=f"测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert len(refresher.pending_changes) == 0        # 没有进待播队列
    # 下一轮 refresh：表格里已经是「等待提审」，diff 不应再把它当变化
    new_p = _project(status=StatusCode.WAITING_SUBMIT)
    new_p.status_raw = SHEET_VALUE
    refresher.sheet_repo.fetch_all = MagicMock(return_value=[new_p])
    refresher.sheet_repo.client.open = MagicMock()
    refresher.sheet_repo.client.open.return_value.worksheet = MagicMock(
        return_value=MagicMock(get_all_values=MagicMock(return_value=[]))
    )
    result = await refresher.refresh_now()
    assert result["changes"] == []
    assert len(refresher.pending_changes) == 0


# ---------- 指令写法 ----------

@pytest.mark.asyncio
async def test_command_accepts_colon_and_rejects_missing_id():
    for text in (f"测试通过：{PID}", f"测试通过 {PID}", f"  测试通过  {PID} "):
        update = _Update(text=text, user_id=ADMIN_ID, chat_id=GROUP_A)
        context = _context(mappings=[_mapping(PID, GROUP_A)])
        await handle_test_pass(update, context)
        assert len(update.message.replies) == 1 and "状态已更新" in update.message.replies[0]

    # 没带编号 → 只给用法提示，不写表格
    update = _Update(text="测试通过", user_id=ADMIN_ID, chat_id=GROUP_A)
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo)
    await handle_test_pass(update, context)
    assert sheet_repo.calls == []
    assert "用法" in update.message.replies[0]
