"""待播队列（ChangeQueue）+ 状态变化不丢的测试。

背景：refresh_now() 会"消费"状态变化（更新 _previous 快照），而它有 5 个
调用方（定时刷新 / 手动刷新 / 商店上架监测 / 在架监控 / 手动「立即监测」）。
任何一个调用方抢先 refresh 一次，别人的状态变化就被吃掉了 —— 客户群永远
收不到那次播报。这就是"有时候改完状态群里没动静"的第二个原因。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue
from src.web.refresher import BackgroundRefresher


def _project(pid: str, status=StatusCode.MAKING) -> Project:
    return Project(
        project_id=pid,
        project_name=f"项目{pid}",
        status=status,
        status_changed_at=datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc),
        sheets=[],
    )


def _refresher(cache=None) -> BackgroundRefresher:
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=[])
    store = MagicMock()
    # 冷启动：库里没有持久化状态 → 第一次 refresh 只建基线（见 refresher 的冷启动判断）
    store.get_project_state = MagicMock(return_value=None)
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    return BackgroundRefresher(sheet_repo, mapping_repo, store, cfg, cache or ProjectCache())


async def _refresh(refresher, projects):
    refresher.sheet_repo.fetch_all = MagicMock(return_value=projects)
    refresher.sheet_repo.client.open = MagicMock()
    refresher.sheet_repo.client.open.return_value.worksheet = MagicMock(
        return_value=MagicMock(get_all_values=MagicMock(return_value=[]))
    )
    return await refresher.refresh_now()


# ---------- ChangeQueue 本身 ----------

def test_change_queue_add_take_ack_requeue():
    q = ChangeQueue()
    p = _project("PRJ-001")
    q.add(p)
    assert len(q) == 1
    assert q.peek() == [p]

    taken = q.take()
    assert taken == [p]
    assert len(q) == 0

    q.add(p)
    q.ack("PRJ-001")
    assert len(q) == 0

    q.add(p)
    q.requeue(p)
    assert q.peek() == [p]


def test_change_queue_same_project_keeps_every_change():
    """同一项目一轮内多次变化**都保留**（2026-12-09 之前只留最新一条）。"""
    q = ChangeQueue()
    old = _project("PRJ-001", StatusCode.MAKING)
    new = _project("PRJ-001", StatusCode.PUBLISHED)
    q.add(old)
    q.add(new)
    assert [p.status for p in q.peek()] == [StatusCode.MAKING, StatusCode.PUBLISHED]
    assert len(q) == 2

    # 紧邻的同状态重复入队只留一条（同一件事被检测了两遍）
    q.add(_project("PRJ-001", StatusCode.PUBLISHED))
    assert len(q) == 2

    # 只摘掉其中一条
    q.ack("PRJ-001", status=StatusCode.MAKING)
    assert [p.status for p in q.peek()] == [StatusCode.PUBLISHED]


# ---------- refresher 集成 ----------

@pytest.mark.asyncio
async def test_detected_change_goes_into_pending_queue():
    """检测到的变化要进待播队列，不能只靠 '跟上次比'"""
    refresher = _refresher()
    await _refresh(refresher, [_project("PRJ-001")])
    # 第二次：状态变了
    await _refresh(refresher, [_project("PRJ-001", StatusCode.PUBLISHED)])

    pending = refresher.pending_changes.peek()
    assert [p.project_id for p in pending] == ["PRJ-001"]
    assert pending[0].status == StatusCode.PUBLISHED


@pytest.mark.asyncio
async def test_pending_change_survives_a_refresh_by_another_caller():
    """核心场景：监测类任务抢先 refresh，不能把别人的状态变化吃掉。

    时间线：
      1. 定时刷新检测到 PRJ-001 状态变了 → 进待播队列
      2. 商店上架监测抢先跑了一次 refresh_now()（它只关心自己的项目）
      3. PRJ-001 的变化必须还在队列里，还能被播出去
    """
    refresher = _refresher()
    await _refresh(refresher, [_project("PRJ-001"), _project("PRJ-002")])
    await _refresh(refresher, [
        _project("PRJ-001", StatusCode.PUBLISHED),
        _project("PRJ-002"),
    ])
    # 另一个调用方抢先 refresh（不播报任何东西）
    await _refresh(refresher, [
        _project("PRJ-001", StatusCode.PUBLISHED),
        _project("PRJ-002"),
    ])

    pending = refresher.pending_changes.peek()
    assert [p.project_id for p in pending] == ["PRJ-001"]


@pytest.mark.asyncio
async def test_note_status_change_syncs_snapshot_to_avoid_duplicate_broadcast():
    """Web 端改状态后要同步 _previous，否则下次 refresh 会播第二遍"""
    refresher = _refresher()
    await _refresh(refresher, [_project("PRJ-001")])

    # 模拟 Web 端内联编辑：改了 cache 里的项目状态
    p = refresher.cache.get("PRJ-001")
    p.status = StatusCode.PUBLISHED
    refresher.note_status_change(p)

    # 下一次 refresh：sheet 里已经是 PUBLISHED → 不该再检测出变化
    result = await _refresh(refresher, [_project("PRJ-001", StatusCode.PUBLISHED)])
    assert result["changes"] == []


@pytest.mark.asyncio
async def test_note_status_change_queues_the_change():
    refresher = _refresher()
    p = _project("PRJ-001", StatusCode.PUBLISHED)
    refresher.note_status_change(p)
    assert [x.project_id for x in refresher.pending_changes.peek()] == ["PRJ-001"]
