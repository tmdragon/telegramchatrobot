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
