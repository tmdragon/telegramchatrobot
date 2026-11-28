"""项目改号：输入校验规则。

改号是跨表写操作,输入必须严格 —— 一个带空格的编号会变成 URL 路径段、
MarkdownV2 code entity、SQLite 主键,每处都可能出问题。
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest

from src.models.project import Project
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue
from src.web.refresher import BackgroundRefresher
from src.web.rename import RenameError, validate_new_id


def test_validate_new_id_strips_surrounding_whitespace():
    """两端空白应该被 strip 掉(用户从表格里复制常带空格)。"""
    assert validate_new_id("  NEW-001  ", "OLD-001") == "NEW-001"


def test_validate_new_id_rejects_blank():
    """空字符串 / 纯空白 → 报错。"""
    with pytest.raises(RenameError):
        validate_new_id("   ", "OLD-001")


def test_validate_new_id_rejects_internal_space():
    """编号内部不能有空格 —— 会破坏 URL 路径段和 MarkdownV2 code entity。"""
    with pytest.raises(RenameError):
        validate_new_id("NEW 001", "OLD-001")


def test_validate_new_id_rejects_tab():
    """编号内部不能有 tab。

    历史上出现过 'FFF-001\\tLucky Panda Slots' 这种脏数据(project_state 表里
    真有一条),就是复制粘贴带进来的 tab。
    """
    with pytest.raises(RenameError):
        validate_new_id("NEW-001\tLucky Panda", "OLD-001")


def test_validate_new_id_rejects_newline():
    with pytest.raises(RenameError):
        validate_new_id("NEW-001\n002", "OLD-001")


def test_validate_new_id_rejects_too_long():
    """超过 64 字符 → 报错(防止把自由文本塞进编号)。"""
    with pytest.raises(RenameError):
        validate_new_id("X" * 65, "OLD-001")


def test_validate_new_id_accepts_max_length():
    assert validate_new_id("X" * 64, "OLD-001") == "X" * 64


def test_validate_new_id_rejects_same_as_old():
    """新编号等于旧编号 → 报错(改了个寂寞)。"""
    with pytest.raises(RenameError):
        validate_new_id("OLD-001", "OLD-001")


def test_validate_new_id_accepts_ios_marker():
    """含 'IOS' 的编号是合法的(平台靠这个子串派生)。"""
    assert validate_new_id("IOS-DD-002", "OLD-001") == "IOS-DD-002"


def test_validate_new_id_error_message_is_actionable():
    """报错信息要说清哪里不对,UI 直接把它显示给用户。"""
    with pytest.raises(RenameError) as exc:
        validate_new_id("NEW 001", "OLD-001")
    assert "空白" in str(exc.value)


# ---------- 内存态 key 同步 ----------

def test_project_rename_to_updates_id_and_recomputes_platform():
    """Project 换编号后 platform 要跟着重算(platform 由编号里的 'IOS' 派生)。"""
    p = Project(project_id="OLD-001")
    assert p.platform == "gp"
    p.rename_to("IOS-NEW-001")
    assert p.project_id == "IOS-NEW-001"
    assert p.platform == "ios"


def test_cache_rename_key_moves_project_to_new_key():
    """cache 的 key 要从旧编号挪到新编号,项目内容不变。"""
    cache = ProjectCache()
    cache.replace([Project(project_id="OLD-001", project_name="测试")])
    assert cache.rename_key("OLD-001", "NEW-001") is True
    assert cache.get("OLD-001") is None
    moved = cache.get("NEW-001")
    assert moved is not None
    assert moved.project_id == "NEW-001"
    assert moved.project_name == "测试"


def test_cache_rename_key_returns_false_when_missing():
    """改一个不存在的编号 → 返回 False,不改任何东西。"""
    cache = ProjectCache()
    assert cache.rename_key("NOPE", "NEW-001") is False


def test_change_queue_rename_key_moves_pending_item():
    """待播队列里的条目要跟着换 key(否则会播出一个已不存在的旧编号)。"""
    q = ChangeQueue()
    q.add(Project(project_id="OLD-001"))
    assert q.rename_key("OLD-001", "NEW-001") is True
    pending = q.peek()
    assert len(pending) == 1
    assert pending[0].project_id == "NEW-001"


def _make_refresher() -> BackgroundRefresher:
    cfg = MagicMock()
    cfg.spreadsheets = []
    return BackgroundRefresher(MagicMock(), MagicMock(), MagicMock(), cfg, ProjectCache())


def test_refresher_rename_key_syncs_previous_snapshot():
    """_previous 快照的 key 必须换 —— 不同步的话下次 refresh 会把新编号当成
    「新出现的项目」→ 多播报一次。"""
    refresher = _make_refresher()
    refresher._previous["OLD-001"] = Project(project_id="OLD-001")
    refresher.rename_key("OLD-001", "NEW-001")
    assert "OLD-001" not in refresher._previous
    assert "NEW-001" in refresher._previous
    assert refresher._previous["NEW-001"].project_id == "NEW-001"


def test_refresher_rename_key_syncs_check_schedules():
    """商店监测/在架监测的调度表以 project_id 为 key,也要换。"""
    refresher = _make_refresher()
    due = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    refresher.store_check_schedule["OLD-001"] = due
    refresher.online_check_schedule["OLD-001"] = due
    refresher.rename_key("OLD-001", "NEW-001")
    assert "OLD-001" not in refresher.store_check_schedule
    assert refresher.store_check_schedule["NEW-001"] == due
    assert "OLD-001" not in refresher.online_check_schedule
    assert refresher.online_check_schedule["NEW-001"] == due


def test_refresher_rename_key_syncs_pending_change_queue():
    """待播队列里的项目也要换 key。"""
    refresher = _make_refresher()
    refresher.pending_changes.add(Project(project_id="OLD-001"))
    refresher.rename_key("OLD-001", "NEW-001")
    pending = refresher.pending_changes.peek()
    assert len(pending) == 1
    assert pending[0].project_id == "NEW-001"
