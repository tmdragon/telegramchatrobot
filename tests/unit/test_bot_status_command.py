"""群指令「测试通过」：状态改「等待AAB包」+ 向 gp-packer 发起打 AAB。

全部用 mock：不发任何真实 Telegram 消息、不碰真实表格、**不向 gp-packer 发任何真实请求**。

锁住的场景：
1. 非 admin（含客户）发的指令被忽略，且**没有任何消息**、不碰表格、不发构建；
2. admin 在 A 群改 A 群的项目 → **先成功发起构建**才写「等待AAB包」+ 同群回执 + 审计；
3. admin 在 A 群改 B 群的项目 → 匹配不到（不在本群的一律不许匹配），不发构建；
4. 请求已发起但写状态失败 → 告警管理群、状态不变、本地仍有构建记录（轮询接得住）；
5. 写完后下一轮 refresh 不再把它当变化（不重复播报）；
6. 构建请求失败（403）→ **状态保持「对方验收中」**、不写表、不进播报队列、
   告警管理群（带完整 detail）、客户群回执不含任何对方报错；
6b. 请求失败后用户可以重发指令（= 新的一次尝试）；上次其实发出去了则领养不重发；
7. 409 → 领养，不重发；
8. 状态前置校验：只有「对方验收中」能改；模糊匹配规则不变。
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
from src.gp_packer_errors import GpPackerAuthError, GpPackerConflict, GpPackerError
from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode
from src.store.bot_build import BotBuildStore
from src.web.cache import ProjectCache
from src.web.refresher import BackgroundRefresher

ADMIN_ID = 7486893080          # 实测就是 @zhuangtailianghao
GROUP_A = "-5441558336"
GROUP_B = "-5536841954"
PID = "PB-0596"
OTHER_PID = "PB-0597"
CALLBACK_BASE = "https://gplove.me"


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
    def __init__(self, *, project_state=None):
        self.audits: list = []
        self.statuses: list[tuple] = []
        self.states: list[tuple] = []
        self.project_state = project_state      # (status_code, status_changed_at, ...)

    def record_status(self, project_id, code, at):
        self.statuses.append((project_id, code))

    def upsert_project_state(self, project_id, code, at, **kw):
        self.states.append((project_id, code))

    def get_project_state(self, project_id):
        return self.project_state

    def append_review_audit(self, audit):
        self.audits.append(audit)


class _Bot:
    def __init__(self):
        self.alerts: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, **kw):
        self.alerts.append((str(chat_id), text))


ADMIN_GROUP = "-1004465951132"      # 内部管理群（scheduler.yaml 的 admin_broadcast_chats）


class _App:
    """假的 FastAPI app：只提供 admin_targets() / _send_alert() 用得到的 state。"""

    def __init__(self, bot):
        self.state = SimpleNamespace(
            admin_broadcast_chats=[ADMIN_GROUP],
            admin_chat_id=ADMIN_ID,
            bot_service=bot,
            notify_log=None,
            notify_dedup_window_seconds=600,
        )


class _GpClient:
    """假的 gp-packer：只记录调用，不发任何真实请求。"""

    def __init__(self, *, error=None, conflict=False, builds=None):
        self.calls: list[dict] = []
        self._error = error
        self._conflict = conflict
        self._builds = builds or []

    async def create_build(self, appid, *, build_type="apk", callback_url=None):
        self.calls.append({"appid": appid, "build_type": build_type, "callback_url": callback_url})
        if self._conflict:
            raise GpPackerConflict("build already running", status=409)
        if self._error is not None:
            raise self._error
        return {"id": 12, "appid": appid, "status": "queued", "build_type": build_type.upper(),
                "version_code": 7}

    async def list_builds(self):
        return self._builds

    async def get_build(self, build_id, *, tail=0):
        return {"id": build_id, "status": "running"}


def _cache_with(*projects: Project) -> ProjectCache:
    cache = ProjectCache()
    cache.replace(list(projects))
    return cache


def _mapping(pid: str, chat_id: str, enabled: bool = True) -> Mapping:
    return Mapping(project_id=pid, chat_id=chat_id, note="", enabled=enabled)


def _context(*, mappings, sheet_repo=None, store=None, refresher=None, cache=None,
             gp_client=None, bot_build_store=None):
    bot = _Bot()
    return SimpleNamespace(bot_data={
        "app": _App(bot),
        "admin_chat_id": ADMIN_ID,
        "cache": cache if cache is not None else _cache_with(_project()),
        "store": store or _Store(),
        "mapping_repo": _MappingRepo(mappings),
        "sheet_repo": sheet_repo or _SheetRepo(),
        "bot_service": bot,
        "refresher": refresher,
        "gp_packer_client": gp_client if gp_client is not None else _GpClient(),
        "bot_build_store": bot_build_store,
        "review_callback_base_url": CALLBACK_BASE,
    })


def _build_store(tmp_path) -> BotBuildStore:
    store = BotBuildStore(tmp_path / "botbuild.db")
    store.init_schema()
    return store


# ---------- 1. 非 admin：完全忽略 ----------

@pytest.mark.asyncio
async def test_non_admin_message_is_ignored_without_any_reply(tmp_path):
    for text in (f"/测试通过 {PID}", f"测试通过 {PID}", f"@prjManager_bot 测试通过 {PID}"):
        update = _Update(text=text, user_id=12345, chat_id=GROUP_A)
        sheet_repo = _SheetRepo()
        gp = _GpClient()
        context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                           gp_client=gp, bot_build_store=_build_store(tmp_path))

        await handle_test_pass(update, context)

        assert update.message.replies == []          # 不回执、不提示
        assert sheet_repo.calls == []               # 也没碰表格
        assert gp.calls == []                       # 更不会去打包
        assert context.bot_data["bot_service"].alerts == []


# ---------- 2. admin 改本群项目：状态 + 构建 + 回执 + 审计 ----------

@pytest.mark.asyncio
async def test_admin_in_group_a_sets_waiting_aab_and_triggers_build(tmp_path):
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    sheet_repo = _SheetRepo()
    gp = _GpClient()
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=store, cache=cache, gp_client=gp, bot_build_store=build_store)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    # 状态写成「等待AAB包」（表格写法用下拉原文）
    assert sheet_repo.calls == [("ss1", "工作表1", 7, 6, SHEET_VALUE)]
    assert project.status is TARGET_STATUS
    assert project.status_raw == SHEET_VALUE
    assert (PID, "WAITING_AAB") in store.states
    # 发起构建：appid 用项目编号原样、build_type 必须显式 aab、回调地址带一次性令牌
    assert len(gp.calls) == 1
    call = gp.calls[0]
    assert call["appid"] == PID
    assert call["build_type"] == "aab"
    assert call["callback_url"].startswith(
        f"{CALLBACK_BASE}/api/review/build-callback/bot:{PID}:")
    assert "token=" in call["callback_url"]
    # 构建记录落库
    rows = build_store.list_open()
    assert len(rows) == 1 and rows[0].build_id == 12 and rows[0].appid == PID
    # 回执：编号 / 原状态 / 新状态 / 已发起打 AAB
    assert len(update.message.replies) == 1
    reply = update.message.replies[0]
    assert PID in reply and "对方验收中" in reply and SHEET_VALUE in reply
    assert "已发起打 AAB" in reply and "build_id=12" in reply
    # 审计
    audit = store.audits[0]
    assert audit.actor_id == str(ADMIN_ID)
    assert audit.action == "bot_status_change"
    assert audit.before == "对方验收中"
    assert f"chat={GROUP_A}" in audit.after and "WAITING_AAB" in audit.after
    assert context.bot_data["bot_service"].alerts == []


@pytest.mark.asyncio
async def test_missing_status_changed_at_still_triggers_build(tmp_path):
    """快照里没有状态时间（status_changed_at=None）时不能炸。"""
    project = _project()
    project.status_changed_at = None
    cache = _cache_with(project)
    sheet_repo = _SheetRepo()
    gp = _GpClient()
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=_Store(), cache=cache, gp_client=gp, bot_build_store=build_store)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert len(gp.calls) == 1
    rows = build_store.list_open()
    assert len(rows) == 1 and rows[0].build_key.startswith(f"bot:{PID}:")
    assert "已发起打 AAB" in update.message.replies[0]


@pytest.mark.asyncio
async def test_episode_falls_back_to_persisted_project_state(tmp_path):
    """F3：内存快照缺状态时间时，幂等键取**本地持久化快照**里的时间 —— 两次指令键相同。"""
    persisted = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    project = _project()
    project.status_changed_at = None
    cache = _cache_with(project)
    gp = _GpClient(error=GpPackerAuthError("forbidden", status=403, detail="no builds grant"))
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=_SheetRepo(),
                       store=_Store(project_state=("CLIENT_REVIEW", persisted, None, None)),
                       cache=cache, gp_client=gp, bot_build_store=build_store)

    await handle_test_pass(_Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID,
                                   chat_id=GROUP_A), context)
    await handle_test_pass(_Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID,
                                   chat_id=GROUP_A), context)

    rows = build_store.list_for_project(PID)
    assert len(rows) == 2                                   # 两次 = 同一 episode 的两次尝试
    assert rows[0].build_key == f"bot:{PID}:{persisted.isoformat()}"
    assert rows[1].build_key == f"bot:{PID}:{persisted.isoformat()}~2"


@pytest.mark.asyncio
async def test_unexpected_error_in_trigger_is_contained(tmp_path):
    """F5：trigger 抛非 GpPacker 异常（这里模拟 sqlite 崩）不能一路抛到 PTB。"""
    project = _project()
    cache = _cache_with(project)
    sheet_repo = _SheetRepo()

    class _BoomStore:
        def list_for_project(self, project_id):
            raise RuntimeError("sqlite3.OperationalError: database is locked")

    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=_Store(), cache=cache, gp_client=_GpClient(),
                       bot_build_store=_BoomStore())
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)                  # 不抛

    assert project.status is StatusCode.CLIENT_REVIEW
    assert sheet_repo.calls == []
    reply = update.message.replies[0]
    # L1：异常可能发生在请求已发出之后 → 文案不能断言「请求没发成功」
    assert "这次处理没走完" in reply and "已通知管理员" in reply and "未改动" in reply
    assert "打 AAB 请求这次没发成功" not in reply
    assert "sqlite" not in reply.lower() and "OperationalError" not in reply
    alerts = context.bot_data["bot_service"].alerts
    assert len(alerts) == 1 and alerts[0][0] == ADMIN_GROUP
    assert "内部异常" in alerts[0][1] and "可能已经发给对方" in alerts[0][1]


# ---------- 3. 跨群：匹配不到，且不发构建 ----------

@pytest.mark.asyncio
async def test_admin_in_group_a_cannot_change_group_b_project(tmp_path):
    sheet_repo = _SheetRepo()
    gp = _GpClient()
    context = _context(mappings=[_mapping(PID, GROUP_B)], sheet_repo=sheet_repo,
                       gp_client=gp, bot_build_store=_build_store(tmp_path))
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == []
    assert gp.calls == []
    assert len(update.message.replies) == 1
    assert "本群没有匹配" in update.message.replies[0]


# ---------- 4. 请求已发起但写状态失败：告警 + 状态不变 + 本地仍有构建记录 ----------

@pytest.mark.asyncio
async def test_write_failure_alerts_admin_and_keeps_status(tmp_path):
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    gp = _GpClient()
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)],
                       sheet_repo=_SheetRepo(fail=True), store=store, cache=cache,
                       gp_client=gp, bot_build_store=build_store)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert project.status is StatusCode.CLIENT_REVIEW      # 状态没动
    assert store.states == [] and store.audits == []       # 不写本地快照、不写审计
    assert len(gp.calls) == 1                              # 请求已经发出去了（顺序：先发请求）
    # 「对方有构建、本地无记录」不允许：构建记录必须在库里，轮询 job 才接得住
    assert len(build_store.list_open()) == 1
    reply = update.message.replies[0]
    # F4：此时构建**已经发起成功**，只是表格没写成 → 文案必须与事实一致
    assert "状态这次没写成功" in reply and "未改动" in reply
    assert "打 AAB 请求这次没发成功" not in reply
    assert "gspread" not in reply and "502" not in reply      # 不含内部细节
    alerts = context.bot_data["bot_service"].alerts
    assert len(alerts) == 1
    assert alerts[0][0] == ADMIN_GROUP                     # 告警落到管理群，不是私聊
    assert "状态写回失败" in alerts[0][1] and "build\\_id\\=12" in alerts[0][1]   # 已转义


# ---------- 5. 写完不重复播报 ----------

@pytest.mark.asyncio
async def test_next_refresh_does_not_detect_the_change_again(tmp_path):
    project = _project()
    cache = _cache_with(project)
    refresher = BackgroundRefresher(MagicMock(), _MappingRepo([]), _Store(), MagicMock(), cache)
    refresher._previous = {PID: _project()}
    refresher._initialized = True
    context = _context(mappings=[_mapping(PID, GROUP_A)], cache=cache, refresher=refresher,
                       bot_build_store=_build_store(tmp_path))
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert len(refresher.pending_changes) == 0
    new_p = _project(status=StatusCode.WAITING_AAB)
    new_p.status_raw = SHEET_VALUE
    refresher.sheet_repo.fetch_all = MagicMock(return_value=[new_p])
    refresher.sheet_repo.client.open = MagicMock()
    refresher.sheet_repo.client.open.return_value.worksheet = MagicMock(
        return_value=MagicMock(get_all_values=MagicMock(return_value=[]))
    )
    result = await refresher.refresh_now()
    assert result["changes"] == []
    assert len(refresher.pending_changes) == 0


# ---------- 6/7. 构建请求失败 / 409 领养 ----------

@pytest.mark.asyncio
async def test_build_request_failure_keeps_status_and_alerts(tmp_path):
    project = _project()
    cache = _cache_with(project)
    store = _Store()
    sheet_repo = _SheetRepo()
    gp = _GpClient(error=GpPackerAuthError(
        "forbidden", status=403, detail="builds not allowed for this appid"))
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=store, cache=cache, gp_client=gp, bot_build_store=build_store)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    # 请求没发成功 → **状态保持「对方验收中」**：不写表、不写本地快照、不写审计
    assert project.status is StatusCode.CLIENT_REVIEW
    assert project.status_raw == "对方验收中"
    assert sheet_repo.calls == []
    assert store.states == [] and store.audits == []
    # 只发了一次构建请求，不自动重试
    assert len(gp.calls) == 1
    # **客户群回执里绝不能出现对方的 detail / HTTP 状态码 / 授权信息**
    reply = update.message.replies[0]
    assert "403" not in reply
    assert "builds not allowed" not in reply
    assert "forbidden" not in reply.lower()
    assert "grant" not in reply.lower()
    assert "HTTP" not in reply
    assert PID in reply
    assert "打 AAB 请求这次没发成功" in reply and "已通知管理员" in reply and "未改动" in reply
    assert "等待AAB包" not in reply
    # 完整 detail 只进**管理群**告警（不是私聊）
    alerts = context.bot_data["bot_service"].alerts
    assert len(alerts) == 1
    assert alerts[0][0] == ADMIN_GROUP
    assert "builds not allowed for this appid" in alerts[0][1]
    # 失败记录落库（已处置，不留 open）；幂等键用的是**变更之前**的状态时间
    episode = datetime(2026, 12, 9, 8, 0, tzinfo=timezone.utc)
    failed = build_store.get(f"bot:{PID}:{episode.isoformat()}")
    assert failed is not None and failed.status == "request_failed"
    assert build_store.list_open() == []


@pytest.mark.asyncio
async def test_build_request_failure_can_be_resent_by_the_user(tmp_path):
    """请求失败后状态没动 → 用户处理完可以直接再发一次指令（= 新的一次尝试）。"""
    project = _project()
    cache = _cache_with(project)
    sheet_repo = _SheetRepo()
    gp = _GpClient(error=GpPackerAuthError("forbidden", status=403, detail="no builds grant"))
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=_Store(), cache=cache, gp_client=gp, bot_build_store=build_store)

    await handle_test_pass(_Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID,
                                   chat_id=GROUP_A), context)
    assert sheet_repo.calls == []

    # 管理员处理完（这里把 mock 换成成功）→ 用户重发同一条指令
    gp._error = None
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)
    await handle_test_pass(update, context)

    assert len(gp.calls) == 2                              # 第二次真的又发了一次
    assert sheet_repo.calls == [("ss1", "工作表1", 7, 6, SHEET_VALUE)]
    assert project.status is TARGET_STATUS
    assert "已发起打 AAB" in update.message.replies[0]
    rows = build_store.list_for_project(PID)
    assert len(rows) == 2                                   # 两次尝试各一条记录
    assert rows[0].status == "request_failed"
    assert rows[1].build_key.endswith("~2") and rows[1].build_id == 12


@pytest.mark.asyncio
async def test_resend_adopts_a_running_build_instead_of_sending_again(tmp_path):
    """上次请求其实发出去了（网络超时被判失败）→ 重发时领养在跑的构建，不重复发。"""
    project = _project()
    cache = _cache_with(project)
    sheet_repo = _SheetRepo()
    gp = _GpClient(error=GpPackerError("request failed: ReadTimeout", status=None))
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=_Store(), cache=cache, gp_client=gp, bot_build_store=build_store)
    await handle_test_pass(_Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID,
                                   chat_id=GROUP_A), context)

    gp._error = None
    gp._builds = [{"id": 77, "appid": PID, "status": "running"}]
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)
    await handle_test_pass(update, context)

    assert len(gp.calls) == 1                              # 没有第二次 POST
    assert "已领养" in update.message.replies[0] and "build_id=77" in update.message.replies[0]
    assert sheet_repo.calls == [("ss1", "工作表1", 7, 6, SHEET_VALUE)]


@pytest.mark.asyncio
async def test_conflict_adopts_the_running_build_without_resending(tmp_path):
    gp = _GpClient(conflict=True, builds=[{"id": 99, "appid": PID, "status": "running"}])
    build_store = _build_store(tmp_path)
    context = _context(mappings=[_mapping(PID, GROUP_A)], gp_client=gp,
                       bot_build_store=build_store)
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert len(gp.calls) == 1                       # 只试了一次，没有重发
    rows = build_store.list_open()
    assert len(rows) == 1 and rows[0].build_id == 99 and rows[0].adopted is True
    assert "已领养" in update.message.replies[0]


# ---------- 8. 状态前置校验 / 模糊匹配 / 写法 ----------

@pytest.mark.asyncio
@pytest.mark.parametrize("status,raw", [
    (StatusCode.PUBLISHED, "已上架"),
    (StatusCode.WAITING_SUBMIT, "等待提审"),
    (StatusCode.ORDERED, "已下单"),
    (StatusCode.SECOND_REVIEW, "复审中"),
])
async def test_other_statuses_are_rejected_without_touching_anything(status, raw, tmp_path):
    project = _project(status=status)
    project.status_raw = raw
    cache = _cache_with(project)
    store = _Store()
    sheet_repo = _SheetRepo()
    gp = _GpClient()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       store=store, cache=cache, gp_client=gp,
                       bot_build_store=_build_store(tmp_path))
    update = _Update(text=f"/测试通过 {PID}", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert sheet_repo.calls == [] and gp.calls == []
    assert project.status is status and project.status_raw == raw
    assert store.states == [] and store.audits == []
    assert context.bot_data["bot_service"].alerts == []
    reply = update.message.replies[0]
    assert PID in reply and raw in reply and "对方验收中" in reply and "状态未改动" in reply


@pytest.mark.asyncio
async def test_fuzzy_hit_with_wrong_status_is_rejected(tmp_path):
    project = _project(status=StatusCode.PUBLISHED)
    project.status_raw = "已上架"
    cache = _cache_with(project)
    gp = _GpClient()
    context = _context(mappings=[_mapping(PID, GROUP_A)], cache=cache, gp_client=gp,
                       bot_build_store=_build_store(tmp_path))
    update = _Update(text="/测试通过 0596", user_id=ADMIN_ID, chat_id=GROUP_A)

    await handle_test_pass(update, context)

    assert gp.calls == []
    assert project.status is StatusCode.PUBLISHED
    assert PID in update.message.replies[0] and "已上架" in update.message.replies[0]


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
async def test_supported_command_forms(text, tmp_path):
    update = _Update(text=text, user_id=ADMIN_ID, chat_id=GROUP_A)
    context = _context(mappings=[_mapping(PID, GROUP_A)],
                       bot_build_store=_build_store(tmp_path))
    await handle_test_pass(update, context)
    assert len(update.message.replies) == 1, text
    assert "状态已更新" in update.message.replies[0], text


@pytest.mark.asyncio
async def test_missing_project_id_gives_usage_hint_and_touches_nothing(tmp_path):
    update = _Update(text="测试通过", user_id=ADMIN_ID, chat_id=GROUP_A)
    sheet_repo = _SheetRepo()
    gp = _GpClient()
    context = _context(mappings=[_mapping(PID, GROUP_A)], sheet_repo=sheet_repo,
                       gp_client=gp, bot_build_store=_build_store(tmp_path))
    await handle_test_pass(update, context)
    assert sheet_repo.calls == [] and gp.calls == []
    assert "用法" in update.message.replies[0]


def test_parse_command_strips_mentions_and_requires_id_right_after():
    assert parse_command("@bot 测试通过 PB-0596") == (True, "PB-0596")
    assert parse_command("/测试通过@bot PB-0596") == (True, "PB-0596")
    assert parse_command("测试通过 PB-0596 @bot") == (True, "PB-0596")
    assert parse_command("/测试通过 pb 0596") == (True, "pb 0596")
    assert parse_command("测试通过") == (True, "")
    assert parse_command("这个包测试通过了") == (False, "")


def test_resolve_ignores_case_and_separators():
    group = [PID, OTHER_PID, "DUND-0002(0001B)-H"]
    for raw in ("PB-0596", "pb-0596", "PB0596", "pb0596", "PB 0596", "pb_0596"):
        assert resolve_project_id(raw, group) == (PID, [])


def test_resolve_prefers_exact_match_over_similar_ones():
    assert resolve_project_id("pb-0596", [PID, "PB-0596-B"]) == (PID, [])


def test_resolve_lists_candidates_when_ambiguous():
    resolved, candidates = resolve_project_id("PB0596", ["PB-0596-A", "PB-0596-B"])
    assert resolved is None
    assert candidates == ["PB-0596-A", "PB-0596-B"]


def test_resolve_returns_nothing_when_no_match():
    assert resolve_project_id("ZZ-9999", [PID, OTHER_PID]) == (None, [])
    assert resolve_project_id("PB", [PID]) == (None, [])
