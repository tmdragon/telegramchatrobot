"""群指令「测试通过」：把项目状态改成「等待提审」。

全部用 mock：不发任何真实 Telegram 消息、不碰真实表格。

锁住的场景：
1. 非 admin（含客户）发的指令被忽略，且**没有任何消息**、不碰表格；
2. admin 在 A 群改 A 群的项目 → 成功 + 同群回执（编号 / 原状态 / 新状态）+ 写审计；
3. admin 在 A 群改 B 群的项目 → 匹配不到（不在本群的一律不许匹配）；
4. 写状态失败 → 告警管理员、状态不变、不假装成功；
5. 写完后下一轮 refresh 不再把它当变化 → 不会重复播报；
6. 指令写法：斜杠 / 带 @ 前缀 / 带 @ 后缀 / `/测试通过@bot` / 原来的普通写法；
7. 模糊匹配：忽略大小写与分隔符；精确优先；多候选拒绝并列出；0 候选提示。
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.bot.status_command import (
    SHEET_VALUE,
    TARGET_STATUS,
    parse_command,
    resolve_project_id,
)
from src.bot.status_command import test_pass_cmd as handle_test_pass
from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode
from src.web.cache import ProjectCache
from src.web.refresher import BackgroundRefresher

ADMIN_ID = 7486893080          # 实测就是 @zhuangtailianghao
GROUP_A = "-5441942922"
GROUP_B = "-5536841954"
PID = "PB-0596"
OTHER_PID = "PB-0597"


def _project(pid: str = PID, status: StatusCode = StatusCode.CLIENT_REVIEW) -> Project:
    return Project(
        project_id=pid, project_name="Master Rummy", status=status,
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


def _cache_with(*projects: Project) -> ProjectCache:
    cache = ProjectCache()
    cache.replace(list(projects))
    return cache


def _mapping(pid: str, chat_id: str, enabled: bool = True) -> Mapping:
    return Mapping(project_id=pid, chat_id=chat_id, note="", enabled=enabled)


def _context(*, mappings, sheet_repo=None, store=None, refresher=None, cache=None):
    return SimpleNamespace(bot_data={
        "admin_chat_id": ADMIN_ID,
        "cache": cache if cache is not None else _cache_with(_project()),
        "store": store or _Store(),
        "mapping_repo": _MappingRepo(mappings),
        "sheet_repo": sheet_repo or _SheetRepo(),
        "bot_service": _Bot(),
        "refresher": refresher,
    })


# ---------- 1. 非 admin：完全忽略 ----------

@pytest.mark.asyncio
async def test_non_admin_message_is_ignored_without_any_reply():
    for text in (f"/测试通过 {PID}", f"测试通过 {PID}", f"@prjManager_bot 测试通过 {PID}"):
        update = _Update(text=text, user_id=12345, chat_id=GROUP_A)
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
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == [("ss1", "工作表1", 7, 6, SHEET_VALUE)]
    assert project.status is TARGET_STATUS
    assert project.status_raw == SHEET_VALUE
    assert (PID, "WAITING_SUBMIT") in store.states
    assert len(update.message.replies) == 1
    reply = update.message.replies[0]
    assert PID in reply and "对方验收中" in reply and SHEET_VALUE in reply
    audit = store.audits[0]
    assert audit.actor_id == str(ADMIN_ID)
    assert audit.action == "bot_status_change"
    assert audit.before == "对方验收中"
    assert f"chat={GROUP_A}" in audit.after and "WAITING_SUBMIT" in audit.after
    assert context.bot_data["bot_service"].alerts == []


# ---------- 3. 跨群：匹配不到 ----------

@pytest.mark.asyncio
async def test_admin_in_group_a_cannot_change_group_b_project():
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_B)], sheet_repo=sheet_repo)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []                       # 没写表格
    assert len(update.message.replies) == 1
    assert "本群没有匹配" in update.message.replies[0]
    assert context.bot_data["store"].audits == []


@pytest.mark.asyncio
async def test_fuzzy_match_never_reaches_a_project_outside_the_group():
    """模糊匹配也不能跨群：输入 pb0596，但本群只有别的项目。"""
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(OTHER_PID, GROUP_A), _mapping(PID, GROUP_B)],
                       sheet_repo=sheet_repo)
    update = _Update(text="/测试通过 pb0596", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []
    assert "本群没有匹配" in update.message.replies[0]


# ---------- 4. 写失败：告警 + 状态不变 ----------

@pytest.mark.asyncio
async def test_write_failure_alerts_admin_and_keeps_status():
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    context = _context(mappings=[_mapping(PID, GROUP_A)],
                       sheet_repo=_SheetRepo(fail=True), store=store, cache=cache)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert project.status is StatusCode.CLIENT_REVIEW
    assert store.states == [] and store.audits == []
    assert "失败" in update.message.replies[0] and "未改动" in update.message.replies[0]
    alerts = context.bot_data["bot_service"].alerts
    assert len(alerts) == 1 and alerts[0][0] == str(ADMIN_ID)


# ---------- 5. 写完不重复播报 ----------

@pytest.mark.asyncio
async def test_next_refresh_does_not_detect_the_change_again():
    project = _project()
    cache = _cache_with(project)
    refresher = BackgroundRefresher(MagicMock(), _MappingRepo([]), _Store(), MagicMock(), cache)
    refresher._previous = {PID: _project()}
    refresher._initialized = True
    context = _context(mappings=[_mapping(PID, GROUP_A)], cache=cache, refresher=refresher)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert len(refresher.pending_changes) == 0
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


# ---------- 6. 写法 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("text", [
    f"/测试通过 {PID}",
    f"测试通过 {PID}",
    f"测试通过：{PID}",
    f"@prjManager_bot 测试通过 {PID}",
    f"测试通过 {PID} @prjManager_bot",
    f"/测试通过@prjManager_bot {PID}",
    f"@prjManager_bot /测试通过 {PID}",
])
async def test_supported_command_forms(text):
    update = _Update(text=text, user_id=ADMIN_ID, chat_id=GROUP_A)
    context = _context(mappings=[_mapping(PID, GROUP_A)])
    await handle_test_pass(update, context)
    assert len(update.message.replies) == 1, text
    assert "状态已更新" in update.message.replies[0], text


@pytest.mark.asyncio
async def test_missing_project_id_gives_usage_hint_and_touches_nothing():
    update = _Update(text="测试通过", user_id=ADMIN_ID, chat_id=GROUP_A)
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo)
    await handle_test_pass(update, context)
    assert sheet_repo.calls == []
    assert "用法" in update.message.replies[0]


def test_parse_command_strips_mentions_and_requires_id_right_after():
    assert parse_command("@bot 测试通过 PB-0596") == (True, "PB-0596")
    assert parse_command("/测试通过@bot PB-0596") == (True, "PB-0596")
    assert parse_command("测试通过 PB-0596 @bot") == (True, "PB-0596")
    assert parse_command("/测试通过 pb 0596") == (True, "pb 0596")   # 空格也算分隔符
    assert parse_command("测试通过") == (True, "")                   # 没编号
    assert parse_command("这个包测试通过了") == (False, "")          # 不是指令


# ---------- 7. 模糊匹配 ----------

def test_resolve_ignores_case_and_separators():
    group = [PID, OTHER_PID, "DUND-0002(0001B)-H"]
    for raw in ("PB-0596", "pb-0596", "PB0596", "pb0596", "PB 0596", "pb_0596"):
        assert resolve_project_id(raw, group) == (PID, [])


def test_resolve_prefers_exact_match_over_similar_ones():
    group = [PID, "PB-0596-B"]                      # 精确的与相似的都在
    assert resolve_project_id("pb-0596", group) == (PID, [])


def test_resolve_lists_candidates_when_ambiguous():
    group = ["PB-0596-A", "PB-0596-B"]
    resolved, candidates = resolve_project_id("PB0596", group)
    assert resolved is None
    assert candidates == ["PB-0596-A", "PB-0596-B"]


def test_resolve_returns_nothing_when_no_match():
    assert resolve_project_id("ZZ-9999", [PID, OTHER_PID]) == (None, [])
    assert resolve_project_id("PB", [PID]) == (None, [])       # 太短不做包含匹配


def test_resolve_supports_parentheses_and_full_width():
    group = ["DUND-0002(0001B)-H", "TTR-6523(6521B）"]
    assert resolve_project_id("dund00020001bh", group) == ("DUND-0002(0001B)-H", [])
    assert resolve_project_id("TTR65236521B", group)[0] == "TTR-6523(6521B）"


@pytest.mark.asyncio
async def test_ambiguous_input_is_rejected_with_candidate_list():
    project_a = _project("PB-0596-A")
    project_b = _project("PB-0596-B")
    cache = _cache_with(project_a, project_b)
    sheet_repo = _SheetRepo()
    context = _context(
        mappings=[_mapping("PB-0596-A", GROUP_A), _mapping("PB-0596-B", GROUP_A)],
        sheet_repo=sheet_repo, cache=cache,
    )
    update = _Update(text="/测试通过 PB0596", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []                       # 不猜、不写
    assert "多个项目匹配" in update.message.replies[0]
    assert "PB-0596-A" in update.message.replies[0] and "PB-0596-B" in update.message.replies[0]


@pytest.mark.asyncio
async def test_zero_candidates_replies_group_has_no_match():
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo)
    update = _Update(text="/测试通过 ZZ-9999", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []
    assert "本群没有匹配 ZZ-9999 的项目" in update.message.replies[0]


# ---------- 8. 状态前置校验：只有「对方验收中」能改 ----------

@pytest.mark.asyncio
async def test_client_review_project_is_accepted():
    """当前状态是 CLIENT_REVIEW（对方验收中）→ 正常改。"""
    project = _project(status=StatusCode.CLIENT_REVIEW)
    cache = _cache_with(project)
    store = _Store()
    context = _context(mappings=[_mapping(PID, GROUP_A)], store=store, cache=cache)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert project.status is TARGET_STATUS
    assert len(store.audits) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status,raw", [
    (StatusCode.PUBLISHED, "已上架"),
    (StatusCode.WAITING_SUBMIT, "等待提审"),
    (StatusCode.ORDERED, "已下单"),
    (StatusCode.SECOND_REVIEW, "复审中"),
    (StatusCode.SUBMITTING, "提审中"),
])
async def test_other_statuses_are_rejected_without_touching_anything(status, raw):
    project = _project(status=status)
    project.status_raw = raw
    cache = _cache_with(project)
    store = _Store()
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=store, cache=cache)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []                       # 不写表格
    assert project.status is status                      # 状态没被改
    assert project.status_raw == raw
    assert store.states == [] and store.audits == []    # 不落库、不写审计
    assert context.bot_data["bot_service"].alerts == []  # 正常拦截，不告警
    assert len(update.message.replies) == 1
    reply = update.message.replies[0]
    assert PID in reply and raw in reply                # 带编号和当前状态
    assert "对方验收中" in reply and "状态未改动" in reply


@pytest.mark.asyncio
async def test_rejection_uses_normalized_status_not_raw_text():
    """判断用归一化结果：表格原始写法是别名（客户测试）也认。"""
    project = _project(status=StatusCode.CLIENT_REVIEW)
    project.status_raw = "客户测试"                       # 归一化后是 CLIENT_REVIEW
    cache = _cache_with(project)
    context = _context(mappings=[_mapping(PID, GROUP_A)], cache=cache)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert project.status is TARGET_STATUS               # 归一化后是对方验收中 → 允许


@pytest.mark.asyncio
async def test_fuzzy_hit_with_wrong_status_is_rejected():
    """模糊匹配命中一个状态不符的项目 → 同样拒绝，零写表。"""
    project = _project(status=StatusCode.PUBLISHED)
    project.status_raw = "已上架"
    cache = _cache_with(project)
    sheet_repo = _SheetRepo()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo, cache=cache)
    update = _Update(text="/测试通过 0596", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []
    assert project.status is StatusCode.PUBLISHED
    assert PID in update.message.replies[0] and "已上架" in update.message.replies[0]
