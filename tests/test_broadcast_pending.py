"""BroadcastSvc.broadcast_pending_changes / 失败落库 的测试。

- 待播队列里的变化要被播出去；发送成功才出队，失败留下轮重试。
- 失败的播报要写进 broadcast_log（success=0）—— 之前只有成功行，
  排查"为什么没播报"时连记录都没有。
"""
from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.broadcast import MAX_NO_TARGET_ATTEMPTS, BroadcastSvc
from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue


def _project(pid: str, status=StatusCode.MAKING) -> Project:
    return Project(project_id=pid, project_name=f"项目{pid}", status=status, sheets=[])


def _svc(bot_service, mapping_repo):
    return BroadcastSvc(
        bot_service, mapping_repo, MagicMock(), ProjectCache(), 111,
        admin_broadcast_chats=[], retry_delays=(0,),
    )


def _mapping_repo(project_ids=("PRJ-001",)):
    repo = MagicMock()
    repo.load_all = MagicMock(return_value=[
        Mapping(project_id=pid, chat_id="-100123", note="", enabled=True,
                last_broadcast_at=None, last_broadcast_status=None, last_error=None)
        for pid in project_ids
    ])
    return repo


class _FakeRefresher:
    def __init__(self):
        self.pending_changes = ChangeQueue()


@pytest.mark.asyncio
async def test_pending_changes_are_broadcast_and_acked():
    sent: list[str] = []

    async def _ok(chat_id, text):
        sent.append(text)

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_ok)
    svc = _svc(bot_service, _mapping_repo())

    refresher = _FakeRefresher()
    refresher.pending_changes.add(_project("PRJ-001"))

    result = await svc.broadcast_pending_changes(refresher)
    assert result["sent"] == 1
    assert len(sent) == 1
    # 播成功 → 出队
    assert refresher.pending_changes.peek() == []


@pytest.mark.asyncio
async def test_failed_broadcast_stays_in_queue_for_retry():
    """发送失败 → 留在队列里，下一轮重试（不能静默丢掉）"""
    attempts = []

    async def _boom(chat_id, text):
        attempts.append(text)
        raise RuntimeError("telegram 400 Bad Request")

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_boom)
    svc = _svc(bot_service, _mapping_repo())

    refresher = _FakeRefresher()
    refresher.pending_changes.add(_project("PRJ-001"))

    result = await svc.broadcast_pending_changes(refresher)
    assert result["sent"] == 0
    assert result["failed"] == 1
    # 失败 → 留在队列里
    assert [p.project_id for p in refresher.pending_changes.peek()] == ["PRJ-001"]


@pytest.mark.asyncio
async def test_no_target_group_is_retried_then_dropped_with_a_trace():
    """没有启用映射的目标群 → **有限重试**后出队并留痕（2026-12-09 之前是静默出队）。

    映射可能只是还没写进表，所以先重试几轮；超过上限才放弃，并写一条
    success=0 的 broadcast_log，排查「为什么没播报」时查得到。
    """
    async def _ok(chat_id, text):
        pass

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_ok)
    store = MagicMock()
    # 空的 mapping 列表 → 没有目标群
    svc = _svc(bot_service, _mapping_repo(project_ids=()))
    svc.store = store

    refresher = _FakeRefresher()
    refresher.pending_changes.add(_project("PRJ-001"))

    for _ in range(MAX_NO_TARGET_ATTEMPTS - 1):
        result = await svc.broadcast_pending_changes(refresher)
        assert result["sent"] == 0
        assert result["failed"] == 0
        assert [p.project_id for p in refresher.pending_changes.peek()] == ["PRJ-001"]

    result = await svc.broadcast_pending_changes(refresher)
    assert result["sent"] == 0
    assert refresher.pending_changes.peek() == []          # 超过上限才放弃
    store.log_broadcast.assert_called()
    assert store.log_broadcast.call_args.kwargs["success"] is False
    assert "没有可播报的目标群" in store.log_broadcast.call_args.kwargs["error"]


@pytest.mark.asyncio
async def test_failed_broadcast_is_logged_with_success_false():
    """失败的播报要写进 broadcast_log —— 之前只写成功行，查不到任何失败记录"""
    async def _boom(chat_id, text):
        raise RuntimeError("telegram 400 Bad Request")

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_boom)
    store = MagicMock()
    svc = BroadcastSvc(
        bot_service, _mapping_repo(), store, ProjectCache(), 111,
        admin_broadcast_chats=[], retry_delays=(0,),
    )

    await svc.broadcast_project(_project("PRJ-001"))

    logged = [
        c.kwargs for c in store.log_broadcast.call_args_list
    ]
    assert logged, "失败没有写进 broadcast_log"
    assert logged[0]["success"] is False
    assert "400" in (logged[0]["error"] or "")


@pytest.mark.asyncio
async def test_broadcast_project_now_acks_its_own_project():
    """监测类任务用它：立刻播这个项目，且不跟 broadcast_pending_changes 重复播"""
    sent: list[str] = []

    async def _ok(chat_id, text):
        sent.append(text)

    bot_service = MagicMock()
    bot_service.send_message = AsyncMock(side_effect=_ok)
    svc = _svc(bot_service, _mapping_repo())

    refresher = _FakeRefresher()
    p = _project("PRJ-001")
    refresher.pending_changes.add(p)

    await svc.broadcast_project_now(refresher, p)
    assert len(sent) == 1
    # 已从队列摘掉 → 后面的 broadcast_pending_changes 不会再播一遍
    assert refresher.pending_changes.peek() == []

    await svc.broadcast_pending_changes(refresher)
    assert len(sent) == 1
