"""播报丢失修复的回归测试（2026-12-09 线上两起事故）。

1. 同群多个项目必须**每个项目各发一条**（不能合并、不能只发第一条）。
2. 映射表读取失败不能被当成成功（以前只发内部群、sent>0 记成功并出队 → 客户群永久漏发）。
3. `broadcast_project_now` 必须**播报成功才出队**（以前先 ack，抛异常就永久丢）。
4. 没有目标群的变化不能静默丢弃：有限重试 + 留痕。
5. 429 按 retry_after 退避；同一个群连续发送有最小间隔。
6. 重启后第一次 refresh 也要检出变化（用库里持久化的状态当旧状态）。
7. 新建项目即播报。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from src.bot.broadcast import (
    MAX_NO_TARGET_ATTEMPTS,
    MIN_INTERVAL_PER_CHAT,
    BroadcastError,
    BroadcastSvc,
)
from src.bot.templates import BroadcastTrigger
from src.models.project import Mapping, Project
from src.models.status import StatusCode
from src.web.change_queue import ChangeQueue

CHAT = "-5441942922"
ADMIN = "-1004465951132"


def _project(pid: str, status: StatusCode = StatusCode.ORDERED) -> Project:
    return Project(project_id=pid, project_name=pid, status=status,
                   status_raw=status.value,
                   status_changed_at=datetime.now(timezone.utc))


class _MappingRepo:
    def __init__(self, mappings, *, fail=False):
        self._mappings = mappings
        self._fail = fail

    def load_all(self):
        if self._fail:
            raise RuntimeError("sheet down")
        return list(self._mappings)


class _Bot:
    def __init__(self, *, errors=()):
        self.sent: list[tuple[str, str]] = []
        self._errors = list(errors)

    async def send_message(self, chat_id, text):
        if self._errors:
            raise self._errors.pop(0)
        self.sent.append((str(chat_id), text))


class _Store:
    def __init__(self):
        self.rows: list[dict] = []

    def log_broadcast(self, **kw):
        self.rows.append(kw)

    def record_status(self, *a, **kw):
        pass

    def save_mapping_snapshot(self, m):
        pass

    def latest_successful_broadcast(self, project_id, chat_id):
        return None

    def find_unbroadcast_projects(self, limit=200):
        return []


class _Refresher:
    def __init__(self):
        self.pending_changes = ChangeQueue()


def _svc(mappings, *, bot=None, store=None, fail=False):
    return BroadcastSvc(
        bot_service=bot or _Bot(),
        mapping_repo=_MappingRepo(mappings, fail=fail),
        store=store or _Store(),
        cache=MagicMock(),
        admin_chat_id=1,
        admin_broadcast_chats=[ADMIN],
        retry_delays=(0.0, 0.0),
    )


def _mapping(pid: str, chat_id: str = CHAT, enabled: bool = True) -> Mapping:
    return Mapping(project_id=pid, chat_id=chat_id, note="", enabled=enabled)


# ---------- 1. 同群多个项目各发一条 ----------

@pytest.mark.asyncio
async def test_three_projects_in_one_group_each_get_their_own_message():
    bot = _Bot()
    svc = _svc([_mapping(p) for p in ("AAW-0385", "AAW-0386", "AAW-0387")], bot=bot)
    refresher = _Refresher()
    for pid in ("AAW-0385", "AAW-0386", "AAW-0387"):
        refresher.pending_changes.add(_project(pid))

    result = await svc.broadcast_pending_changes(refresher)

    assert result["sent"] == 3
    to_group = [text for chat, text in bot.sent if chat == CHAT]
    assert len(to_group) == 3                      # 同一个群三条，不是一条
    assert sum(1 for chat, _ in bot.sent if chat == ADMIN) == 3
    assert len(refresher.pending_changes) == 0     # 全部出队


# ---------- 2. 映射表读失败不能当成功 ----------

@pytest.mark.asyncio
async def test_mapping_load_failure_raises_instead_of_pretending_success():
    bot = _Bot()
    svc = _svc([], bot=bot, fail=True)
    with pytest.raises(BroadcastError):
        await svc.broadcast_project(_project("AAW-0385"))
    assert bot.sent == []                           # 一条都没发


@pytest.mark.asyncio
async def test_mapping_load_failure_keeps_the_change_in_the_queue():
    bot = _Bot()
    svc = _svc([], bot=bot, fail=True)
    refresher = _Refresher()
    refresher.pending_changes.add(_project("AAW-0385"))

    result = await svc.broadcast_pending_changes(refresher)

    assert result["failed"] == 1
    assert len(refresher.pending_changes) == 1      # 还在队列里，下一轮重试
    # 只允许有给管理员私聊的告警，不能往任何群里发
    assert [chat for chat, _ in bot.sent if chat in (CHAT, ADMIN)] == []


# ---------- 3. 成功才出队 ----------

@pytest.mark.asyncio
async def test_broadcast_project_now_keeps_the_change_when_sending_fails():
    bot = _Bot(errors=[RuntimeError("telegram down")] * 3)
    svc = _svc([_mapping("AAW-0385")], bot=bot)
    refresher = _Refresher()
    project = _project("AAW-0385")
    refresher.pending_changes.add(project)

    result = await svc.broadcast_project_now(refresher, project)

    assert result["failed"] == 1
    assert len(refresher.pending_changes) == 1      # 没成功就不出队


@pytest.mark.asyncio
async def test_broadcast_project_now_acks_only_after_success():
    bot = _Bot()
    svc = _svc([_mapping("AAW-0385")], bot=bot)
    refresher = _Refresher()
    project = _project("AAW-0385")
    refresher.pending_changes.add(project)

    result = await svc.broadcast_project_now(refresher, project)

    assert result["sent"] >= 1
    assert len(refresher.pending_changes) == 0


@pytest.mark.asyncio
async def test_broadcast_project_now_does_not_raise_when_broadcast_raises():
    svc = _svc([], fail=True)
    refresher = _Refresher()
    project = _project("AAW-0385")
    refresher.pending_changes.add(project)

    result = await svc.broadcast_project_now(refresher, project)   # 不抛异常

    assert result["failed"] == 1
    assert len(refresher.pending_changes) == 1


# ---------- 4. 没有目标群不静默丢 ----------

@pytest.mark.asyncio
async def test_change_without_targets_is_retried_then_recorded():
    bot = _Bot()
    store = _Store()
    svc = _svc([], bot=bot, store=store)          # 既没有项目映射，也没有内部群
    svc.admin_broadcast_chats = []
    refresher = _Refresher()
    refresher.pending_changes.add(_project("AAW-0385"))

    for _ in range(MAX_NO_TARGET_ATTEMPTS - 1):
        await svc.broadcast_pending_changes(refresher)
        assert len(refresher.pending_changes) == 1     # 还在重试
    await svc.broadcast_pending_changes(refresher)

    assert len(refresher.pending_changes) == 0         # 超过次数才放弃
    assert store.rows and store.rows[-1]["success"] is False
    assert "没有可播报的目标群" in store.rows[-1]["error"]
    # 只允许有给管理员私聊的告警，不能往任何群里发
    assert [chat for chat, _ in bot.sent if chat in (CHAT, ADMIN)] == []
    assert any(chat == "1" for chat, _ in bot.sent)    # 放弃时告警管理员


# ---------- 5. 429 与同群间隔 ----------

@pytest.mark.asyncio
async def test_retry_after_from_telegram_is_respected():
    class _RetryAfter(Exception):
        retry_after = 0.05

    bot = _Bot(errors=[_RetryAfter("Too Many Requests")])
    svc = _svc([_mapping("AAW-0385")], bot=bot)
    svc.retry_delays = (0.0,)                        # 自己的退避是 0，但要用对方的 retry_after

    started = asyncio.get_event_loop().time()
    result = await svc.broadcast_project(_project("AAW-0385"))
    elapsed = asyncio.get_event_loop().time() - started

    assert result["sent"] == 2                       # 客户群 + 内部群都发出去了
    assert len(bot.sent) == 2                        # 第一次被 429 拒，重试后成功
    assert elapsed >= 0.05                           # 按对方给的 retry_after 等了


@pytest.mark.asyncio
async def test_minimum_interval_between_sends_to_the_same_chat():
    bot = _Bot()
    svc = _svc([_mapping("AAW-0385"), _mapping("AAW-0386")], bot=bot)
    started = asyncio.get_event_loop().time()
    await svc.broadcast_project(_project("AAW-0385"))
    await svc.broadcast_project(_project("AAW-0386"))
    elapsed = asyncio.get_event_loop().time() - started
    assert elapsed >= MIN_INTERVAL_PER_CHAT          # 同一个群两条之间有间隔


# ---------- 6/7. 队列与刷新 ----------

def test_queue_keeps_every_change_of_a_project_and_counts_attempts():
    queue = ChangeQueue()
    p1 = _project("AAW-0385", StatusCode.ORDERED)
    p2 = _project("AAW-0385", StatusCode.MAKING)
    queue.add(p1)
    queue.add(p2)                                    # 同一项目又变了一次
    assert len(queue) == 2                            # 两条都保留
    assert queue.requeue(p2) == 1
    assert queue.requeue(p2) == 2
    assert queue.attempts("AAW-0385") == 2
    queue.ack("AAW-0385", status=StatusCode.MAKING)   # 只摘掉一条
    assert [p.status for p in queue.peek()] == [StatusCode.ORDERED]
    queue.ack("AAW-0385")
    assert queue.attempts("AAW-0385") == 0


@pytest.mark.asyncio
async def test_two_changes_of_one_project_both_get_broadcast():
    """同一项目一轮内变了两次 → 两条都要播出去。"""
    bot = _Bot()
    svc = _svc([_mapping("AAW-0385")], bot=bot)
    refresher = _Refresher()
    refresher.pending_changes.add(_project("AAW-0385", StatusCode.ORDERED))
    refresher.pending_changes.add(_project("AAW-0385", StatusCode.MAKING))

    result = await svc.broadcast_pending_changes(refresher)

    to_group = [text for chat, text in bot.sent if chat == CHAT]
    assert len(to_group) == 2
    assert result["sent"] == 2
    assert len(refresher.pending_changes) == 0


def test_store_find_unbroadcast_projects_is_read_only(tmp_path):
    from src.store.db import Store

    store = Store(tmp_path / "recon.db")
    store.init_schema()
    store.upsert_project_state("AAW-0385", "ORDERED", datetime.now(timezone.utc))
    rows = store.find_unbroadcast_projects()
    assert [r["project_id"] for r in rows] == ["AAW-0385"]
    # 记一条成功播报后就不再是欠账
    store.log_broadcast(project_id="AAW-0385", chat_id=CHAT, status_code="ORDERED",
                        message_text="x", sent_at=datetime.now(timezone.utc),
                        success=True, error=None)
    assert store.find_unbroadcast_projects() == []
