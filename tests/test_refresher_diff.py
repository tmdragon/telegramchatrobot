"""BackgroundRefresher diff detection tests.

变化检测：track previous state, return list of changed projects.
首次 refresh 不算变化（避免重启后立刻全员播报）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.models.project import Project
from src.models.status import StatusCode
from src.store.db import Store
from src.web.cache import ProjectCache
from src.web.refresher import BackgroundRefresher


def _make_project(pid: str, status=StatusCode.MAKING, status_changed_at=None) -> Project:
    return Project(
        project_id=pid, project_name=f"项目{pid}", status=status,
        status_changed_at=status_changed_at or datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc),
        status_history=[(status, status_changed_at or datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc))],
        sheets=[],
    )


def _make_refresher(sheet_repo, mapping_repo, store, cfg, cache) -> BackgroundRefresher:
    return BackgroundRefresher(sheet_repo, mapping_repo, store, cfg, cache)


async def _refresh(refresher, projects: list[Project]) -> dict:
    """调 refresher.refresh_now() 并 mock sheet_repo.fetch_all 返回给定 projects。"""
    refresher.sheet_repo.fetch_all = MagicMock(return_value=projects)
    refresher.sheet_repo.client.open = MagicMock()
    refresher.sheet_repo.client.open.return_value.worksheet = MagicMock(
        return_value=MagicMock(get_all_values=MagicMock(return_value=[]))
    )
    return await refresher.refresh_now()


@pytest.mark.asyncio
async def test_first_refresh_on_cold_start_returns_no_changes():
    """冷启动（库里一条 project_state 都没有）：第一次 refresh 只建基线，不算变化。

    否则全新部署会把全部项目当成"新项目"播一遍。
    """
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    store.get_project_state = MagicMock(return_value=None)   # 冷启动：库里什么都没有
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    result = await _refresh(refresher, [_make_project("PRJ-001"), _make_project("PRJ-002")])
    assert result["is_first_refresh"] is True
    assert result["changes"] == []
    # cache 应已填
    assert cache.get("PRJ-001") is not None
    assert cache.get("PRJ-002") is not None


@pytest.mark.asyncio
async def test_first_refresh_detects_changes_against_persisted_state(tmp_path):
    """重启后的第一次 refresh 也要检出变化（2026-12-09 线上事故）。

    判据是库里持久化的 project_state：状态码变了、或库里根本没有这条记录（新项目）
    都算变化；状态码没变的不算。
    """
    store = _real_store(tmp_path)
    old_time = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
    store.upsert_project_state("PRJ-001", StatusCode.MAKING.value, old_time)   # 没变
    store.upsert_project_state("PRJ-002", StatusCode.MAKING.value, old_time)   # 变了

    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    result = await _refresh(refresher, [
        _make_project("PRJ-001", status=StatusCode.MAKING),          # 与库里一致 → 不算
        _make_project("PRJ-002", status=StatusCode.CLIENT_REVIEW),   # 与库里不同 → 算
        _make_project("PRJ-003", status=StatusCode.ORDERED),         # 库里没有 → 算（新项目）
    ])

    assert result["is_first_refresh"] is True
    changed = {p.project_id for p in result["changes"]}
    assert changed == {"PRJ-002", "PRJ-003"}
    assert len(refresher.pending_changes) == 2     # 都进了待播队列


@pytest.mark.asyncio
async def test_second_refresh_with_no_changes_returns_empty():
    """无变化的二次 refresh：changes 为空。"""
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    p1 = _make_project("PRJ-001")
    p2 = _make_project("PRJ-002")
    await _refresh(refresher, [p1, p2])

    # 第二次拉同样数据
    p1b = _make_project("PRJ-001")
    p2b = _make_project("PRJ-002")
    result = await _refresh(refresher, [p1b, p2b])
    assert result["is_first_refresh"] is False
    assert result["changes"] == []


@pytest.mark.asyncio
async def test_status_code_change_is_detected():
    """status_code 从 MAKING → CLIENT_REVIEW 视为变化。"""
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    await _refresh(refresher, [_make_project("PRJ-001", status=StatusCode.MAKING)])

    # 第二次：status 变了
    p_changed = _make_project("PRJ-001", status=StatusCode.CLIENT_REVIEW)
    result = await _refresh(refresher, [p_changed])
    assert len(result["changes"]) == 1
    assert result["changes"][0].project_id == "PRJ-001"
    assert result["changes"][0].status == StatusCode.CLIENT_REVIEW


@pytest.mark.asyncio
async def test_status_changed_at_change_alone_is_not_detected():
    """status_changed_at 单独变化（同 code）不算变化 —— 因为 SheetRepo 每次刷新
    重建 dict 时都会把 status_changed_at 重写为 fetched_at，会造成误判。
    只比 status 码。"""
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    old_time = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    await _refresh(refresher, [_make_project("PRJ-001", status=StatusCode.MAKING,
                                              status_changed_at=old_time)])

    # 第二次：同一 status，但时间戳变了（模拟 SheetRepo 重建 dict 重写时间）
    new_time = datetime(2026, 9, 20, 15, 0, tzinfo=timezone.utc)
    p_changed = _make_project("PRJ-001", status=StatusCode.MAKING,
                              status_changed_at=new_time)
    result = await _refresh(refresher, [p_changed])
    assert result["changes"] == []


@pytest.mark.asyncio
async def test_new_project_is_detected():
    """新增项目（之前不存在）算变化。"""
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    await _refresh(refresher, [_make_project("PRJ-001")])

    # 第二次：多了一个项目
    result = await _refresh(refresher, [
        _make_project("PRJ-001"),
        _make_project("PRJ-002"),  # new
    ])
    assert len(result["changes"]) == 1
    assert result["changes"][0].project_id == "PRJ-002"


@pytest.mark.asyncio
async def test_multiple_changes_in_one_refresh():
    """同一次 refresh 内多个项目变化，全部返回。"""
    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    store = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    await _refresh(refresher, [
        _make_project("PRJ-001", status=StatusCode.MAKING),
        _make_project("PRJ-002", status=StatusCode.MAKING),
        _make_project("PRJ-003", status=StatusCode.MAKING),
    ])

    # 第二次：001 变了、002 不变、003 变了
    result = await _refresh(refresher, [
        _make_project("PRJ-001", status=StatusCode.CLIENT_REVIEW),  # changed
        _make_project("PRJ-002", status=StatusCode.MAKING),       # same
        _make_project("PRJ-003", status=StatusCode.PUBLISHED),     # changed
    ])
    changed_ids = sorted(p.project_id for p in result["changes"])
    assert changed_ids == ["PRJ-001", "PRJ-003"]


# ---------- status_changed_at 持久化 ----------
#
# 判定逻辑在 `Store.hydrate_project_state`；`BackgroundRefresher._hydrate_status_changed_at`
# 只是转发过去。所以这里用**真 Store** 断言实际行为，而不是断言 mock 的调用次数——
# 否则转发一次就把断言绕过去了，测试等于没测。

def _real_store(tmp_path) -> Store:
    store = Store(tmp_path / "state.db")
    store.init_schema()
    return store


@pytest.mark.asyncio
async def test_hydrate_first_seen_uses_fetched_at_and_persists(tmp_path):
    """首次见到：写入 project_state，时间为 fetch 给的时间。"""
    store = _real_store(tmp_path)

    initial = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    p = _make_project("PRJ-001", status=StatusCode.MAKING, status_changed_at=initial)
    store.hydrate_project_state([p])

    # 首次见到 → 时间保持不变，并落库
    assert p.status_changed_at == initial
    state = store.get_project_state("PRJ-001")
    assert state[0] == StatusCode.MAKING.value
    assert state[1] == initial


@pytest.mark.asyncio
async def test_hydrate_unchanged_status_uses_stored_time(tmp_path):
    """状态码未变：project 的 status_changed_at 被库里的旧时间覆盖。"""
    store = _real_store(tmp_path)

    stored_time = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
    store.upsert_project_state("PRJ-001", StatusCode.MAKING.value, stored_time)

    fetched_at = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    p = _make_project("PRJ-001", status=StatusCode.MAKING, status_changed_at=fetched_at)
    store.hydrate_project_state([p])

    # status_changed_at 应该是 stored_time，而不是 fetched_at
    assert p.status_changed_at == stored_time
    # 状态码没变 → 库里的时间也不该被改写
    assert store.get_project_state("PRJ-001")[1] == stored_time


@pytest.mark.asyncio
async def test_hydrate_status_changed_uses_new_time_and_updates(tmp_path):
    """状态码变化：用新时间，并更新 project_state。"""
    store = _real_store(tmp_path)

    old_time = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
    store.upsert_project_state("PRJ-001", StatusCode.MAKING.value, old_time)  # 之前是 MAKING

    new_time = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    p = _make_project("PRJ-001", status=StatusCode.CLIENT_REVIEW,
                      status_changed_at=new_time)  # 现在是 CLIENT_REVIEW
    store.hydrate_project_state([p])

    assert p.status_changed_at == new_time
    state = store.get_project_state("PRJ-001")
    assert state[0] == StatusCode.CLIENT_REVIEW.value
    assert state[1] == new_time


@pytest.mark.asyncio
async def test_hydrate_skips_projects_with_none_status(tmp_path):
    store = _real_store(tmp_path)

    p = Project(
        project_id="PRJ-001", project_name=None, status=None,
        status_changed_at=None, status_history=[], sheets=[],
    )
    store.hydrate_project_state([p])

    # status=None（payment 也 None）时不写库
    assert store.get_project_state("PRJ-001") is None


@pytest.mark.asyncio
async def test_refresh_now_uses_hydrated_status_changed_at_in_changes(tmp_path):
    """refresh_now 之后 cache 里的 Project 应该用持久化的 status_changed_at。"""
    store = _real_store(tmp_path)
    stored_time = datetime(2026, 9, 18, 9, 0, tzinfo=timezone.utc)
    store.upsert_project_state("PRJ-001", StatusCode.MAKING.value, stored_time)

    sheet_repo = MagicMock()
    mapping_repo = MagicMock()
    cfg = MagicMock()
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表")]
    cache = ProjectCache()
    refresher = _make_refresher(sheet_repo, mapping_repo, store, cfg, cache)

    new_fetch = datetime(2026, 9, 20, 12, 0, tzinfo=timezone.utc)
    await _refresh(refresher, [_make_project("PRJ-001",
                                              status=StatusCode.MAKING,
                                              status_changed_at=new_fetch)])
    # cache 中的项目应该是 stored_time（持久化）
    cached = cache.get("PRJ-001")
    assert cached.status_changed_at == stored_time