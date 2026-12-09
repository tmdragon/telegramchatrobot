"""bot 发出的 MarkdownV2 文本必须能被 Telegram 解析。

背景：BotService.send_message 用 parse_mode="MarkdownV2" 发消息，Telegram 对
保留字符（``_ * [ ] ( ) ~ ` > # + - = | { } . !``）要求必须转义，否则整条消息
以 400 Bad Request 被拒 —— **群里一条都收不到**。

真实事故：项目名 "BetGo-Combo Seven" 里的 `-` 没转义 → 播报发不出去。
而项目名是 sheet 里的自由文本，只有部分项目含保留字符，所以表现为"有时候没播报"。

本文件用独立实现的校验器（tests/markdown_v2.py）检查各类 bot 文本。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot import commands as C
from src.bot.templates import render_broadcast
from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.web.cache import ProjectCache
from tests.markdown_v2 import validate_markdown_v2


pytestmark = pytest.mark.asyncio


NOW = datetime.now(timezone.utc)

# 真实 sheet 里出现过的、会触发 MarkdownV2 解析失败的项目名
REAL_NAMES = [
    "BetGo-Combo Seven",
    "X-Lucky Crazy 777",
    "K1-Slots Game",
    "Mostbet - Teen Patti Gold",
    "Livescore-sport games",
    "Teen Patti Gold - Online Card Games",
]


def _project(**kw) -> Project:
    base = dict(
        project_id="PAK-001",
        project_name="项目一",
        package_name="com.example.pkg1",
        status=StatusCode.MAKING,
        status_raw="制作中",
        status_changed_at=NOW,
        sheets=[],
    )
    base.update(kw)
    return Project(**base)


def _update(user_id: int = 42, chat_id: int = -100123):
    u = MagicMock()
    u.effective_user = MagicMock()
    u.effective_user.id = user_id
    u.effective_chat = MagicMock()
    u.effective_chat.id = chat_id
    u.message = MagicMock()
    u.message.reply_text = AsyncMock()
    return u


def _ctx(**bot_data):
    c = MagicMock()
    c.args = []
    c.bot_data = bot_data
    return c


def _mapping_repo(project_id: str = "PAK-001", chat_id: str = "-100123"):
    repo = MagicMock()
    repo.load_all = MagicMock(return_value=[
        Mapping(project_id=project_id, chat_id=chat_id, note="", enabled=True,
                last_broadcast_at=None, last_broadcast_status=None, last_error=None),
    ])
    return repo


def _reply_text(u) -> tuple[str, str | None]:
    args = u.message.reply_text.await_args
    return args.args[0], args.kwargs.get("parse_mode")


# ---------- render_broadcast ----------

@pytest.mark.parametrize("name", REAL_NAMES)
def test_broadcast_is_markdown_v2_safe_for_real_project_names(name):
    """真实项目名含 - / 空格 → 播报文本必须转义，否则 Telegram 拒收"""
    p = _project(project_name=name)
    text = render_broadcast(p, Mapping(project_id="PAK-001", chat_id="-100123"), NOW, False)
    errors = validate_markdown_v2(text)
    assert not errors, f"项目名 {name!r} 导致播报无法发送: {errors}"


@pytest.mark.parametrize(
    "raw",
    ["制作中(第二版)", "Game*Beta", "My_Game", "已上架#1", "a.b!c", "x=y", "z|w"],
)
def test_broadcast_is_markdown_v2_safe_for_status_raw(raw):
    """状态原文也是 sheet 自由文本，同样要转义"""
    p = _project(status_raw=raw)
    text = render_broadcast(p, Mapping(project_id="PAK-001", chat_id="-100123"), NOW, False)
    errors = validate_markdown_v2(text)
    assert not errors, f"状态原文 {raw!r} 导致播报无法发送: {errors}"


def test_broadcast_escapes_name_but_keeps_readable():
    """转义后项目名仍然可读（\\- 而不是删掉字符）"""
    p = _project(project_name="BetGo-Combo Seven")
    text = render_broadcast(p, Mapping(project_id="PAK-001", chat_id="-100123"), NOW, False)
    assert "BetGo\\-Combo Seven" in text
    assert "BetGo-Combo" not in text  # 裸的 - 不能出现


def test_broadcast_package_name_inside_code_entity_is_not_over_escaped():
    """包名在代码实体里：只转义 \\ 和 `，不能把 . 也转义（会显示成 com\\.example）"""
    p = _project(package_name="com.example.pkg1")
    text = render_broadcast(p, Mapping(project_id="PAK-001", chat_id="-100123"), NOW, False)
    assert "`com.example.pkg1`" in text
    assert "com\\.example" not in text


# ---------- commands ----------

async def test_status_reply_is_markdown_v2_safe():
    """/status 的回复也不能因为项目名含保留字符而发不出去"""
    cache = ProjectCache()
    cache.replace([_project(project_name="BetGo-Combo Seven")])
    u = _update()
    await C.status_cmd(u, _ctx(
        cache=cache, mapping_repo=_mapping_repo(),
        admin_chat_id=111, admin_broadcast_chats=[],
    ))
    # 补上参数（_ctx 默认 args=[] 会走用法提示分支）
    text, parse_mode = _reply_text(u)
    assert parse_mode == "MarkdownV2"
    assert not validate_markdown_v2(text), validate_markdown_v2(text)


async def test_status_reply_with_query_is_markdown_v2_safe():
    cache = ProjectCache()
    cache.replace([_project(project_name="BetGo-Combo Seven")])
    u = _update()
    c = _ctx(cache=cache, mapping_repo=_mapping_repo(),
             admin_chat_id=111, admin_broadcast_chats=[])
    c.args = ["PAK-001"]
    await C.status_cmd(u, c)
    text, parse_mode = _reply_text(u)
    assert parse_mode == "MarkdownV2"
    errors = validate_markdown_v2(text)
    assert not errors, errors


async def test_force_broadcast_reply_is_markdown_v2_safe():
    """回复里的 sent=0 skipped=0 —— = 是保留字符"""
    svc = MagicMock()
    svc.broadcast_all = AsyncMock(return_value={"sent": 1, "skipped": 0, "failed": 0})
    u = _update(user_id=111, chat_id=111)
    await C.force_broadcast_cmd(u, _ctx(broadcast_svc=svc, admin_chat_id=111))
    text, parse_mode = _reply_text(u)
    assert parse_mode == "MarkdownV2"
    errors = validate_markdown_v2(text)
    assert not errors, errors


async def test_dryrun_reply_is_markdown_v2_safe():
    """dryrun 预览是"代码块套代码块"，内层反引号没转义会截断代码块"""
    from src.bot.templates import render_dryrun_preview

    preview = render_dryrun_preview(
        _project(project_name="BetGo-Combo Seven"),
        Mapping(project_id="PAK-001", chat_id="-100123"),
        NOW,
    )
    svc = MagicMock()
    svc.broadcast_all = AsyncMock(return_value={"sent": 1, "preview": preview})
    u = _update(user_id=111, chat_id=111)
    await C.dryrun_cmd(u, _ctx(broadcast_svc=svc, admin_chat_id=111))
    text, parse_mode = _reply_text(u)
    assert parse_mode == "MarkdownV2"
    errors = validate_markdown_v2(text)
    assert not errors, errors
    # 只能有一对代码块围栏
    assert text.count("```") == 2, text


async def test_projects_reply_is_markdown_v2_safe():
    """/projects 的表格在代码块里 —— 里面不能有裸反引号/反斜杠"""
    cache = ProjectCache()
    cache.replace([_project(project_name="BetGo-Combo Seven")])
    u = _update()
    await C.projects_cmd(u, _ctx(
        cache=cache, mapping_repo=_mapping_repo(),
        admin_chat_id=111, admin_broadcast_chats=[],
    ))
    text, parse_mode = _reply_text(u)
    assert parse_mode == "MarkdownV2"
    errors = validate_markdown_v2(text)
    assert not errors, errors


async def test_projects_reply_with_backtick_in_package_name():
    """包名里带反引号 → 会截断代码块，必须转义"""
    cache = ProjectCache()
    cache.replace([_project(package_name="com.weird`name.pkg")])
    u = _update()
    await C.projects_cmd(u, _ctx(
        cache=cache, mapping_repo=_mapping_repo(),
        admin_chat_id=111, admin_broadcast_chats=[],
    ))
    text, parse_mode = _reply_text(u)
    errors = validate_markdown_v2(text)
    assert not errors, errors


# ---------- 内部群消息 / 告警 ----------

def _svc(bot_service, mapping_repo=None):
    from src.bot.broadcast import BroadcastSvc
    return BroadcastSvc(
        bot_service,
        mapping_repo or _mapping_repo(),
        MagicMock(),
        ProjectCache(),
        111,
        admin_broadcast_chats=["-1004465951132"],
        retry_delays=(0,),
    )


def test_internal_stuck_reminder_is_markdown_v2_safe():
    """滞留提醒：项目编号带 - 就是保留字符，不转义的话内部群永远收不到"""
    svc = _svc(MagicMock())
    text = svc._render_internal_text(
        _project(project_id="TTR-1001", project_name="BetGo-Combo Seven")
    )
    errors = validate_markdown_v2(text)
    assert not errors, errors


async def test_broadcast_and_failure_alert_are_markdown_v2_safe():
    """播报失败告警自己也必须发得出去 —— 否则失败就是彻底静默的"""
    captured: list[str] = []

    async def _capture(chat_id, text):
        captured.append(text)
        raise RuntimeError("telegram 400 Bad Request")

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_capture)
    svc = _svc(bot_service)
    await svc.broadcast_project(
        _project(project_id="TTR-1001", project_name="BetGo-Combo Seven")
    )
    assert captured, "没有捕获到任何发送尝试"
    for text in captured:
        errors = validate_markdown_v2(text)
        assert not errors, f"这条消息发不出去: {errors}\n{text}"


async def test_custom_broadcast_escapes_holiday_preset():
    """节日预设祝福语里有 "!"（保留字符），不转义整条祝福发不出去"""
    captured: list[str] = []

    async def _capture(chat_id, text):
        captured.append(text)

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_capture)
    svc = _svc(bot_service)
    await svc.broadcast_custom_to_all_groups("🎊 新春快乐!\n祝您新年大吉,阖家幸福! 🧧")
    assert captured
    for text in captured:
        errors = validate_markdown_v2(text)
        assert not errors, f"这条消息发不出去: {errors}\n{text}"


# ---------- 群指令「测试通过」链路的管理群告警 ----------

BOT_ALERT_TEXTS = [
    # 发起构建失败（build_trigger._fail）
    "⚠ 发起 AAB 构建失败：project=PB-0596 appid=PB-0596 HTTP 403："
    "builds not allowed for this appid（状态未改动，仍可重发 /测试通过）",
    # 写表失败（status_command）
    "⚠ 测试通过：PB-0596 打 AAB 已发起（build_id=12），但状态写回失败 RuntimeError，"
    "状态未改动（仍为「对方验收中」）",
    # 构建成功但状态写回失败（build_result._on_success）
    "⚠ AAB 构建成功但状态写回失败：project=PB-0596 表格写失败（请人工核对表格状态，本次不播报）",
    # 构建失败 / 超时（build_result._alert）
    "⚠ AAB 构建未完成：project=PB-0596 对方长时间没有构建结果（状态留在「等待AAB包」）",
    # 本次验收的构建已结束（build_trigger）
    "⚠ PB-0596 本次验收的构建已结束（status=succeeded），指令没有重复发起构建，请人工核对项目状态",
]


class _AlertApp:
    """只提供 send_admin_alert → _send_alert 用得到的 state。"""

    def __init__(self):
        self.sent: list[tuple[str, str]] = []
        outer = self

        class _BotService:
            async def send_message(self, chat_id, text):
                outer.sent.append((str(chat_id), text))

        self.state = MagicMock()
        self.state.bot_service = _BotService()
        self.state.admin_broadcast_chats = ["-1004465951132"]
        self.state.admin_chat_id = 7486893080
        self.state.notify_log = None
        self.state.notify_dedup_window_seconds = 600


@pytest.mark.parametrize("text", BOT_ALERT_TEXTS)
async def test_bot_admin_alerts_are_markdown_v2_safe(text):
    """群指令链路的管理群告警必须发得出去（send_message 强制 MarkdownV2）。

    2026-12-09 事故：改用 send_admin_alert 时丢了转义 → 三条告警全部被 Telegram 拒收，
    管理群一条都收不到（delivered=[]）。
    """
    from src.web.notify_alerts import send_admin_alert

    # 原始文本本来就非法（= - _ . 等没转义），证明是 send_admin_alert 的转义救了它
    assert validate_markdown_v2(text), "这条原文应该是非法的，测试才有意义"

    app = _AlertApp()
    delivered = await send_admin_alert(app, text)

    assert delivered == ["-1004465951132"]
    assert len(app.sent) == 1
    sent_text = app.sent[0][1]
    errors = validate_markdown_v2(sent_text)
    assert not errors, f"这条告警发不出去: {errors}\n{sent_text}"


async def test_bot_admin_alert_escapes_backslash_in_error_text():
    """错误文本里带反斜杠（Windows 路径 / 转义序列）也不能产生非法转义。"""
    from src.web.notify_alerts import send_admin_alert

    app = _AlertApp()
    await send_admin_alert(app, r"⚠ 写状态失败 C:\Users\aa\sheet.xlsx (errno=13)")
    errors = validate_markdown_v2(app.sent[0][1])
    assert not errors, errors


# ---------- 通知接口的管理群告警模板（经 _send_alert 直送，不做二次转义） ----------

GP_NOTIFY_ERRORS = [
    "HTTP 403：token lacks notifications grant (appid=PB-0596)",
    "request failed: ConnectError: [Errno 110] Connection timed out",
    r"C:\Users\aa\gp_packer\cert.pem not found",
    "rate limited (60/min) — retry_after=30",
    "对方返回：项目已存在_重复提交（中文括号不受影响）",
    "unknown error",
]


@pytest.mark.parametrize("error", GP_NOTIFY_ERRORS)
def test_gp_notify_alert_is_markdown_v2_safe(error):
    """建项目后通知 gp-packer 失败的告警必须发得出去（2026-12-09 实测恒为非法）。"""
    from src.bot.notify_templates import render_gp_notify_alert

    text = render_gp_notify_alert(project_id="PB-0596", error=error, now=NOW)
    errors = validate_markdown_v2(text)
    assert not errors, f"这条告警发不出去: {errors}\n{text}"


def test_all_notify_alert_templates_are_markdown_v2_safe():
    """四个管理群告警模板一个都不能坏（改 gp-packer 那个不能连累其它三个）。"""
    from src.bot.notify_templates import (
        render_ad_conflict_alert,
        render_gp_notify_alert,
        render_status_write_alert,
        render_unmatched_alert,
    )

    texts = [
        render_unmatched_alert(project_id="PB-0596", package_name="com.a.b",
                               apk_url="https://x/y.apk", now=NOW),
        render_ad_conflict_alert(project_id="PB-0596", project_name="BetGo-Combo Seven",
                                 sheet_ad_info="abc", request_ad_info="xyz", now=NOW),
        render_status_write_alert(project_id="PB-0596", target_status="等待提审",
                                  error="gspread 502 (retry=3)", actor="bot-build", now=NOW),
        render_gp_notify_alert(project_id="PB-0596", error="HTTP 403 (grant=missing)",
                               now=NOW),
    ]
    for text in texts:
        assert not validate_markdown_v2(text), validate_markdown_v2(text)


async def test_gp_notify_alert_is_not_double_escaped():
    """模板走 _send_alert 直送：发出的文本必须与模板输出逐字一致（不能再转义一次）。"""
    from src.bot.notify_templates import render_gp_notify_alert
    from src.web.notify_alerts import alert_gp_notify_failed

    app = _AlertApp()
    delivered = await alert_gp_notify_failed(
        app, project_id="PB-0596", error="HTTP 403 (grant=missing)", now=NOW,
    )
    assert delivered == ["-1004465951132"]
    expected = render_gp_notify_alert(
        project_id="PB-0596", error="HTTP 403 (grant=missing)", now=NOW,
    )
    assert app.sent[0][1] == expected
    assert not validate_markdown_v2(app.sent[0][1])


# ---------- 校验器自检 ----------

def test_validator_flags_known_bad_text():
    """校验器本身要靠谱：裸的保留字符必须被抓出来"""
    assert validate_markdown_v2("BetGo-Combo Seven")
    assert validate_markdown_v2("a=b")
    assert validate_markdown_v2("制作中(第二版)")
    assert validate_markdown_v2("x`y")


def test_validator_accepts_known_good_text():
    assert validate_markdown_v2("📊 *`PAK-001` 项目一*\n▸ 包名：`com.example.pkg1`") == []
    assert validate_markdown_v2("📊 *`PAK-001` BetGo\\-Combo Seven*") == []
    assert validate_markdown_v2("```\ncode block\n```") == []
