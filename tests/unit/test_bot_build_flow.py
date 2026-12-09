"""群指令触发的 AAB 构建：终态消费 + 回调接口。

全部 mock：不发任何真实 Telegram 消息、不碰真实表格、不向 gp-packer 发任何真实请求。

口径（用户 2026-12-09 拍板）：
- 构建成功 → 状态从「等待AAB包」改成「等待提审」，并按现有播报规则播报（进待播队列）；
- 构建失败 / 取消 / 超时 → 状态留在「等待AAB包」，只告警管理员 + 结构化日志，
  不自动重试、不向客户群发消息；
- 回调与轮询共用同一条落库路径，回调令牌一次性。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.bot.build_result import BUILD_TIMEOUT_SECONDS, process_open_builds
from src.bot.build_trigger import make_build_key, trigger_build
from src.gp_packer_errors import GpPackerAuthError
from src.review.build_callback import hash_token
from src.store.bot_build import BotBuild, BotBuildStore
from src.web.app import create_app

PROJECT = "PB-0596"
BASE = "https://gplove.me"


def _store(tmp_path) -> BotBuildStore:
    store = BotBuildStore(tmp_path / "botbuild.db")
    store.init_schema()
    return store


class _Gp:
    def __init__(self, *, create_error=None, conflict=False, builds=None, get_payload=None,
                 get_error=None):
        self.create_calls: list[dict] = []
        self.get_calls: list[int] = []
        self._create_error = create_error
        self._conflict = conflict
        self._builds = builds or []
        self._get_payload = get_payload
        self._get_error = get_error

    async def create_build(self, appid, *, build_type="apk", callback_url=None):
        self.create_calls.append({"appid": appid, "build_type": build_type,
                                  "callback_url": callback_url})
        if self._conflict:
            from src.gp_packer_errors import GpPackerConflict
            raise GpPackerConflict("build already running", status=409)
        if self._create_error is not None:
            raise self._create_error
        return {"id": 12, "appid": appid, "status": "queued", "build_type": "AAB",
                "version_code": 7}

    async def list_builds(self):
        return self._builds

    async def get_build(self, build_id, *, tail=0):
        self.get_calls.append(build_id)
        if self._get_error is not None:
            raise self._get_error
        return self._get_payload or {"id": build_id, "status": "running"}


def _row(store: BotBuildStore, *, build_id=12, status="queued", requested_at=None,
         result_received=False) -> BotBuild:
    row = BotBuild(
        build_key=make_build_key(PROJECT, requested_at or datetime.now(timezone.utc)),
        project_id=PROJECT, appid=PROJECT, callback_token_hash=hash_token("tok"),
        requested_at=requested_at or datetime.now(timezone.utc),
        build_id=build_id, status=status, result_received=result_received,
    )
    return store.save(row)


# ---------- 发起 ----------

@pytest.mark.asyncio
async def test_trigger_sends_aab_build_with_callback_token(tmp_path):
    store = _store(tmp_path)
    gp = _Gp()
    result = await trigger_build(
        gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT, appid=PROJECT,
        changed_at=datetime.now(timezone.utc),
    )
    assert result["ok"] is True and result["build_id"] == 12
    assert gp.create_calls[0]["build_type"] == "aab"
    assert gp.create_calls[0]["appid"] == PROJECT
    assert "/api/review/build-callback/bot:" in gp.create_calls[0]["callback_url"]


@pytest.mark.asyncio
async def test_trigger_is_idempotent_for_the_same_change(tmp_path):
    store = _store(tmp_path)
    gp = _Gp()
    changed_at = datetime.now(timezone.utc)
    await trigger_build(gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT,
                        appid=PROJECT, changed_at=changed_at)
    second = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                 project_id=PROJECT, appid=PROJECT, changed_at=changed_at)
    assert len(gp.create_calls) == 1              # 第二次没有再发
    assert second["reused"] is True


@pytest.mark.asyncio
async def test_trigger_403_alerts_and_records_the_server_detail(tmp_path, caplog):
    store = _store(tmp_path)
    gp = _Gp(create_error=GpPackerAuthError(
        "forbidden", status=403, detail="builds not allowed for this appid"))
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    result = await trigger_build(
        gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT, appid=PROJECT,
        changed_at=datetime.now(timezone.utc), alert_admin=_alert,
    )
    assert result["ok"] is False
    assert "builds not allowed for this appid" in result["error"]     # detail 完整保留
    assert len(gp.create_calls) == 1                                   # 不重试
    assert alerts and "发起 AAB 构建失败" in alerts[0]
    assert store.list_open() == []                                     # 失败记录已处置


@pytest.mark.asyncio
async def test_trigger_conflict_adopts_without_resending(tmp_path):
    store = _store(tmp_path)
    gp = _Gp(conflict=True, builds=[{"id": 99, "appid": PROJECT, "status": "running"}])
    result = await trigger_build(
        gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT, appid=PROJECT,
        changed_at=datetime.now(timezone.utc),
    )
    assert result["ok"] is True and result["adopted"] is True and result["build_id"] == 99
    assert len(gp.create_calls) == 1


# ---------- 终态消费 ----------

def _app(cache_project):
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    store = MagicMock()
    app = create_app(cfg, store, MagicMock(), MagicMock())
    cache = MagicMock()
    cache.get = MagicMock(return_value=cache_project)
    app.state.cache = cache
    return app


@pytest.mark.asyncio
async def test_success_sets_waiting_submit_and_enqueues_broadcast(tmp_path):
    store = _store(tmp_path)
    row = _row(store, status="succeeded", result_received=True)
    app = _app(SimpleNamespace(project_id=PROJECT))
    written: list[str] = []

    async def _fake_set_status(app_obj, project_id, *, value, actor):
        written.append(value)
        return SimpleNamespace(ok=True, written=True, error=None)

    import src.bot.build_result as br
    br.set_project_status = _fake_set_status          # 避免碰真实表格
    refresher = SimpleNamespace(
        note_status_change=MagicMock(),
        pending_changes=SimpleNamespace(),
    )
    app.state.refresher = refresher
    app.state.broadcast_svc = SimpleNamespace(
        broadcast_pending_changes=AsyncMock(return_value={"sent": 1}))

    stats = await process_open_builds(app, store=store, gp_client=_Gp())

    assert written == ["等待提审"]
    refresher.note_status_change.assert_called_once()
    app.state.broadcast_svc.broadcast_pending_changes.assert_awaited_once()
    assert stats["succeeded"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_failure_only_alerts_and_leaves_status(tmp_path):
    store = _store(tmp_path)
    row = _row(store, status="failed", result_received=True)
    app = _app(SimpleNamespace(project_id=PROJECT))
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    import src.bot.build_result as br
    br.set_project_status = AsyncMock()               # 不应该被调用
    app.state.refresher = SimpleNamespace(
        note_status_change=MagicMock(), pending_changes=SimpleNamespace())
    app.state.broadcast_svc = SimpleNamespace(broadcast_pending_changes=AsyncMock())

    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    br.set_project_status.assert_not_awaited()        # 状态不改
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()  # 不发客户群
    assert alerts and "等待AAB包" in alerts[0]
    assert stats["failed"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_poll_fallback_records_terminal_state(tmp_path):
    store = _store(tmp_path)
    row = _row(store)
    gp = _Gp(get_payload={"id": 12, "appid": PROJECT, "status": "succeeded",
                          "version_code": 7})
    app = _app(SimpleNamespace(project_id=PROJECT))
    import src.bot.build_result as br
    br.set_project_status = AsyncMock(return_value=SimpleNamespace(ok=True, error=None))
    app.state.refresher = SimpleNamespace(
        note_status_change=MagicMock(), pending_changes=SimpleNamespace())
    app.state.broadcast_svc = SimpleNamespace(broadcast_pending_changes=AsyncMock())

    stats = await process_open_builds(app, store=store, gp_client=gp)

    assert gp.get_calls == [12]                       # 轮询了一次
    assert stats["polled"] == 1 and stats["succeeded"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_timeout_alerts_without_retry(tmp_path):
    store = _store(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(seconds=BUILD_TIMEOUT_SECONDS + 60)
    row = _row(store, requested_at=old)
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    app = _app(SimpleNamespace(project_id=PROJECT))
    app.state.refresher = SimpleNamespace(
        note_status_change=MagicMock(), pending_changes=SimpleNamespace())
    app.state.broadcast_svc = SimpleNamespace(broadcast_pending_changes=AsyncMock())

    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    assert stats["timeout"] == 1
    assert alerts and "长时间没有构建结果" in alerts[0]
    assert store.get(row.build_key).consumed is True


# ---------- 回调接口（同一路径） ----------

def _client_with_bot_build(tmp_path):
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    store = MagicMock()
    app = create_app(cfg, store, MagicMock(), MagicMock())
    bot_store = _store(tmp_path)
    app.state.bot_build_store = bot_store
    review_store = MagicMock()
    review_store.get = MagicMock(return_value=None)     # 没有提审任务的构建记录
    app.state.review_build_store = review_store
    return TestClient(app), bot_store


def test_callback_records_result_for_bot_build(tmp_path):
    http, bot_store = _client_with_bot_build(tmp_path)
    row = _row(bot_store)
    token = "plain-token"
    bot_store.save(BotBuild(
        build_key=row.build_key, project_id=PROJECT, appid=PROJECT,
        callback_token_hash=hash_token(token), requested_at=row.requested_at,
        build_id=12, status="queued",
    ))
    response = http.post(
        f"/api/review/build-callback/{row.build_key}?token={token}",
        json={"id": 12, "appid": PROJECT, "status": "succeeded", "version_code": 7},
    )
    assert response.status_code == 200 and response.json() == {"ok": True}
    saved = bot_store.get(row.build_key)
    assert saved.result_received is True and saved.status == "succeeded"
    # 重放一律无效
    again = http.post(
        f"/api/review/build-callback/{row.build_key}?token={token}",
        json={"id": 12, "appid": PROJECT, "status": "succeeded"},
    )
    assert again.status_code == 401


def test_callback_rejects_wrong_token_and_wrong_appid(tmp_path):
    http, bot_store = _client_with_bot_build(tmp_path)
    row = _row(bot_store)
    bad = http.post(f"/api/review/build-callback/{row.build_key}?token=nope",
                    json={"id": 12, "appid": PROJECT, "status": "succeeded"})
    assert bad.status_code == 401
    good_token = "plain-token"
    bot_store.save(BotBuild(
        build_key=row.build_key, project_id=PROJECT, appid=PROJECT,
        callback_token_hash=hash_token(good_token), requested_at=row.requested_at,
        build_id=12, status="queued",
    ))
    mismatch = http.post(
        f"/api/review/build-callback/{row.build_key}?token={good_token}",
        json={"id": 12, "appid": "OTHER-001", "status": "succeeded"},
    )
    assert mismatch.status_code == 401


def test_callback_rejects_non_terminal_status(tmp_path):
    http, bot_store = _client_with_bot_build(tmp_path)
    row = _row(bot_store)
    token = "plain-token"
    bot_store.save(BotBuild(
        build_key=row.build_key, project_id=PROJECT, appid=PROJECT,
        callback_token_hash=hash_token(token), requested_at=row.requested_at,
        build_id=12, status="queued",
    ))
    response = http.post(f"/api/review/build-callback/{row.build_key}?token={token}",
                         json={"id": 12, "appid": PROJECT, "status": "running"})
    assert response.status_code == 400
