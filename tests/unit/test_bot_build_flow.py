"""群指令触发的 AAB 构建：发起 / 终态消费 / 回调接口。

全部 mock：不发任何真实 Telegram 消息、不碰真实表格、不向 gp-packer 发任何真实请求。
**用 monkeypatch 替换依赖，不改模块属性**（避免污染整个 pytest session）。

口径（用户 2026-12-09 拍板）：
- 发起：先落记录再发请求；409 领养不重发；403 等失败**不自动重试**、告警**管理群**、
  日志里保留对方完整 detail；同一次「验收中」幂等，不重复发。
- 请求失败后状态不动 → 用户可以重发指令：每次重发是一条新记录（键带 ``~N``）；
  重发前先看对方有没有**在跑**的构建，有就领养、不重发。
- 成功 → 状态改「等待提审」+ 按现有播报规则播报；**状态写回失败必须告警管理群**。
- 失败 / 取消 / 超时 → 只告警 + 日志，不重试、不发客户群。
- 回调令牌一次性；路径与提审任务共用 `/api/review/build-callback/{key}?token=`。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from src.bot.build_result import ADOPT_GRACE_SECONDS, BUILD_TIMEOUT_SECONDS, process_open_builds
from src.bot.build_trigger import make_build_key, trigger_build
from src.gp_packer_errors import GpPackerAuthError, GpPackerConflict, GpPackerError
from src.review.build_callback import hash_token
from src.store.bot_build import BotBuild, BotBuildStore
from src.web.app import create_app

PROJECT = "PB-0596"
BASE = "https://gplove.me"
ADMIN_GROUP = "-1004465951132"
ADMIN_ID = 7486893080


def _store(tmp_path) -> BotBuildStore:
    store = BotBuildStore(tmp_path / "botbuild.db")
    store.init_schema()
    return store


class _Gp:
    def __init__(self, *, create_error=None, conflict=False, builds=None, get_payload=None):
        self.create_calls: list[dict] = []
        self.get_calls: list[int] = []
        self._create_error = create_error
        self._conflict = conflict
        self._builds = builds or []
        self._get_payload = get_payload

    async def create_build(self, appid, *, build_type="apk", callback_url=None):
        self.create_calls.append({"appid": appid, "build_type": build_type,
                                  "callback_url": callback_url})
        if self._conflict:
            raise GpPackerConflict("build already running", status=409)
        if self._create_error is not None:
            raise self._create_error
        return {"id": 12, "appid": appid, "status": "queued", "build_type": "AAB",
                "version_code": 7}

    async def list_builds(self):
        return self._builds

    async def get_build(self, build_id, *, tail=0):
        self.get_calls.append(build_id)
        return self._get_payload or {"id": build_id, "status": "running"}


def _row(store: BotBuildStore, *, build_id=12, status="queued", requested_at=None,
         result_received=False) -> BotBuild:
    return store.save(BotBuild(
        build_key=make_build_key(PROJECT, requested_at or datetime.now(timezone.utc)),
        project_id=PROJECT, appid=PROJECT, callback_token_hash=hash_token("tok"),
        requested_at=requested_at or datetime.now(timezone.utc),
        build_id=build_id, status=status, result_received=result_received,
    ))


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
async def test_trigger_is_idempotent_for_the_same_episode(tmp_path):
    store = _store(tmp_path)
    gp = _Gp()
    episode = datetime.now(timezone.utc)
    await trigger_build(gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT,
                        appid=PROJECT, changed_at=episode)
    second = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                 project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert len(gp.create_calls) == 1              # 第二次没有再发
    assert second["reused"] is True


@pytest.mark.asyncio
async def test_trigger_does_not_auto_retry_after_a_failed_request(tmp_path):
    """一次调用里失败就失败，不自动重试（重发只能由用户再发一次指令）。"""
    store = _store(tmp_path)
    episode = datetime.now(timezone.utc)
    gp = _Gp(create_error=GpPackerAuthError("forbidden", status=403, detail="no builds grant"))
    first = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert first["ok"] is False
    assert len(gp.create_calls) == 1              # 没有自动重试
    assert first["attempt"] == 1


@pytest.mark.asyncio
async def test_resend_after_failure_starts_a_new_attempt(tmp_path):
    """用户处理完再发一次指令 → 新的一次尝试（键带 ~2），真的会再发请求。"""
    store = _store(tmp_path)
    episode = datetime.now(timezone.utc)
    gp = _Gp(create_error=GpPackerAuthError("forbidden", status=403, detail="no builds grant"))
    await trigger_build(gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT,
                        appid=PROJECT, changed_at=episode)
    gp._create_error = None
    second = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                 project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert second["ok"] is True and second["attempt"] == 2 and second["reused"] is False
    assert len(gp.create_calls) == 2
    assert second["build_key"].endswith("~2")
    assert store.get(second["build_key"]).build_id == 12


@pytest.mark.asyncio
async def test_resend_adopts_a_running_build_instead_of_sending_again(tmp_path):
    """上次请求其实发出去了（网络超时被判失败）→ 重发时领养在跑的构建，不重复发。"""
    store = _store(tmp_path)
    episode = datetime.now(timezone.utc)
    gp = _Gp(create_error=GpPackerError("request failed: ReadTimeout"))
    await trigger_build(gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT,
                        appid=PROJECT, changed_at=episode)
    gp._create_error = None
    gp._builds = [{"id": 77, "appid": PROJECT, "status": "running"}]
    second = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                 project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert second["ok"] is True and second["adopted"] is True and second["build_id"] == 77
    assert len(gp.create_calls) == 1              # 没有第二次 POST


@pytest.mark.asyncio
async def test_resend_ignores_finished_builds_from_earlier(tmp_path):
    """重发前只认**在跑**的构建：对方列表里只剩终态老构建时不能拿来临养顶数。"""
    store = _store(tmp_path)
    episode = datetime.now(timezone.utc)
    gp = _Gp(create_error=GpPackerError("request failed: ReadTimeout"))
    await trigger_build(gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT,
                        appid=PROJECT, changed_at=episode)
    gp._create_error = None
    gp._builds = [{"id": 5, "appid": PROJECT, "status": "succeeded"}]
    second = await trigger_build(gp_client=gp, store=store, callback_base=BASE,
                                 project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert second["ok"] is True and second["adopted"] is False and second["build_id"] == 12
    assert len(gp.create_calls) == 2


@pytest.mark.asyncio
async def test_trigger_403_alerts_admin_group_and_records_detail(tmp_path):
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


@pytest.mark.asyncio
async def test_trigger_conflict_does_not_adopt_a_finished_build(tmp_path):
    """F2：409 之后对方列表里只有终态老构建 → 不领养（口径与轮询 job 一致），判失败。"""
    store = _store(tmp_path)
    gp = _Gp(conflict=True, builds=[{"id": 5, "appid": PROJECT, "status": "succeeded"}])
    result = await trigger_build(
        gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT, appid=PROJECT,
        changed_at=datetime.now(timezone.utc),
    )
    assert result["ok"] is False and result["adopted"] is False
    assert result["build_id"] is None
    assert len(gp.create_calls) == 1              # 不重发
    assert store.list_open() == []                 # 失败记录已处置


@pytest.mark.asyncio
async def test_finished_episode_alerts_instead_of_silently_claiming_notified(tmp_path):
    """F4：本次验收的构建已结束 → 不重发，但**必须真的告警**（回执会写「已通知管理员」）。"""
    store = _store(tmp_path)
    row = _row(store, status="succeeded", result_received=True)
    row.consumed = True
    store.save(row)
    gp = _Gp()
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    result = await trigger_build(
        gp_client=gp, store=store, callback_base=BASE, project_id=PROJECT, appid=PROJECT,
        changed_at=row.requested_at, alert_admin=_alert,
    )
    assert result["ok"] is False and result["reused"] is True
    assert gp.create_calls == []                    # 没有再发请求
    assert alerts and "已结束" in alerts[0] and PROJECT in alerts[0]


@pytest.mark.asyncio
async def test_record_is_saved_before_the_request_is_sent(tmp_path):
    """先落记录再发请求：POST 之后崩溃时，轮询 job 能靠这条记录领养对方的构建。"""
    store = _store(tmp_path)
    episode = datetime.now(timezone.utc)
    seen: list[str] = []

    class _ExplodingGp(_Gp):
        async def create_build(self, appid, *, build_type="apk", callback_url=None):
            # 请求发出去了，但进程在落库前崩溃
            seen.append(store.get(make_build_key(PROJECT, episode)).status)
            raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await trigger_build(gp_client=_ExplodingGp(), store=store, callback_base=BASE,
                            project_id=PROJECT, appid=PROJECT, changed_at=episode)
    assert seen == ["requested"]                 # 发请求时记录已经在库里


# ---------- 终态消费 ----------

def _app(cache_project):
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock())
    cache = MagicMock()
    cache.get = MagicMock(return_value=cache_project)
    app.state.cache = cache
    app.state.refresher = SimpleNamespace(
        note_status_change=MagicMock(), pending_changes=SimpleNamespace())
    app.state.broadcast_svc = SimpleNamespace(
        broadcast_pending_changes=AsyncMock(return_value={"sent": 1}))
    return app


@pytest.mark.asyncio
async def test_success_sets_waiting_submit_and_broadcasts_once(tmp_path, monkeypatch):
    """构建成功 → 状态改「等待提审」；播报只由 status_writer 发一次，不重复入 refresher 队列。"""
    store = _store(tmp_path)
    row = _row(store, status="succeeded", result_received=True)
    app = _app(SimpleNamespace(project_id=PROJECT))
    written: list[str] = []

    async def _fake_set_status(app_obj, project_id, *, value, actor):
        written.append(value)
        return SimpleNamespace(ok=True, written=True, error=None)

    monkeypatch.setattr("src.bot.build_result.set_project_status", _fake_set_status)

    stats = await process_open_builds(app, store=store, gp_client=_Gp())

    assert written == ["等待提审"]
    # 服务器版 status_writer 写成功后会自己播报一次 → 这里不能再进待播队列，否则客户群两条
    app.state.refresher.note_status_change.assert_not_called()
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()
    assert stats["succeeded"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_success_but_status_write_failed_alerts_admin_group(tmp_path, monkeypatch):
    """构建成功但状态没写回 —— 必须告警（最需要人介入的情况之一）。"""
    store = _store(tmp_path)
    row = _row(store, status="succeeded", result_received=True)
    app = _app(SimpleNamespace(project_id=PROJECT))
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    async def _fail_set_status(app_obj, project_id, *, value, actor):
        return SimpleNamespace(ok=False, written=False, error="表格写失败")

    monkeypatch.setattr("src.bot.build_result.set_project_status", _fail_set_status)

    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    assert stats["succeeded"] == 1
    assert alerts, "构建成功但状态写回失败必须告警"
    assert "状态写回失败" in alerts[0] and PROJECT in alerts[0]
    # 状态没改成 → 不播报
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_failure_only_alerts_and_leaves_status(tmp_path, monkeypatch):
    store = _store(tmp_path)
    row = _row(store, status="failed", result_received=True)
    app = _app(SimpleNamespace(project_id=PROJECT))
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    set_status = AsyncMock()
    monkeypatch.setattr("src.bot.build_result.set_project_status", set_status)

    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    set_status.assert_not_awaited()                 # 状态不改
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()  # 不发客户群
    assert alerts and "等待AAB包" in alerts[0]
    assert stats["failed"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_poll_fallback_records_terminal_state(tmp_path, monkeypatch):
    store = _store(tmp_path)
    row = _row(store)
    gp = _Gp(get_payload={"id": 12, "appid": PROJECT, "status": "succeeded",
                          "version_code": 7})
    app = _app(SimpleNamespace(project_id=PROJECT))
    monkeypatch.setattr(
        "src.bot.build_result.set_project_status",
        AsyncMock(return_value=SimpleNamespace(ok=True, error=None)),
    )

    stats = await process_open_builds(app, store=store, gp_client=gp)

    assert gp.get_calls == [12]
    assert stats["polled"] == 1 and stats["succeeded"] == 1
    assert store.get(row.build_key).consumed is True


@pytest.mark.asyncio
async def test_missing_build_id_adopts_the_running_build(tmp_path):
    """POST 发出去了但没记到 build_id → 轮询 job 领养对方那次**在跑**的构建，绝不重发。"""
    store = _store(tmp_path)
    row = store.save(BotBuild(
        build_key=make_build_key(PROJECT, datetime.now(timezone.utc)),
        project_id=PROJECT, appid=PROJECT, callback_token_hash=hash_token("tok"),
        requested_at=datetime.now(timezone.utc), build_id=None, status="requested",
    ))
    gp = _Gp(builds=[{"id": 77, "appid": PROJECT, "status": "running"}])
    app = _app(SimpleNamespace(project_id=PROJECT))

    stats = await process_open_builds(app, store=store, gp_client=gp)

    assert stats["adopted"] == 1
    saved = store.get(row.build_key)
    assert saved.build_id == 77 and saved.adopted is True
    assert gp.create_calls == []                    # 没有再发请求


@pytest.mark.asyncio
async def test_missing_build_id_does_not_adopt_a_finished_build(tmp_path, monkeypatch):
    """F2：对方列表里只有**上一轮的终态构建** → 不得领养、不得改状态、不得播报。"""
    store = _store(tmp_path)
    row = store.save(BotBuild(
        build_key=make_build_key(PROJECT, datetime.now(timezone.utc)),
        project_id=PROJECT, appid=PROJECT, callback_token_hash=hash_token("tok"),
        requested_at=datetime.now(timezone.utc), build_id=None, status="requested",
    ))
    gp = _Gp(builds=[{"id": 5, "appid": PROJECT, "status": "succeeded"}])
    app = _app(SimpleNamespace(project_id=PROJECT))
    set_status = AsyncMock()
    monkeypatch.setattr("src.bot.build_result.set_project_status", set_status)

    stats = await process_open_builds(app, store=store, gp_client=gp)

    assert stats["adopted"] == 0 and stats["succeeded"] == 0
    saved = store.get(row.build_key)
    assert saved.build_id is None and saved.adopted is False
    assert saved.consumed is False                  # 还在宽限期里，等下一轮
    set_status.assert_not_awaited()                 # 状态不改
    app.state.refresher.note_status_change.assert_not_called()
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()  # 不播报
    assert gp.create_calls == []                    # 也不重发


@pytest.mark.asyncio
async def test_missing_build_id_with_only_finished_build_times_out(tmp_path, monkeypatch):
    """F2：宽限期过后仍只有终态老构建 → 告警 + 标记已处置，仍然不改状态、不播报、不重发。"""
    store = _store(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(seconds=ADOPT_GRACE_SECONDS + 60)
    row = store.save(BotBuild(
        build_key=make_build_key(PROJECT, old), project_id=PROJECT, appid=PROJECT,
        callback_token_hash=hash_token("tok"), requested_at=old,
        build_id=None, status="requested",
    ))
    gp = _Gp(builds=[{"id": 5, "appid": PROJECT, "status": "succeeded"}])
    app = _app(SimpleNamespace(project_id=PROJECT))
    set_status = AsyncMock()
    monkeypatch.setattr("src.bot.build_result.set_project_status", set_status)
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    stats = await process_open_builds(app, store=store, gp_client=gp, alert_admin=_alert)

    assert stats["timeout"] == 1 and stats["adopted"] == 0
    assert alerts and "没拿到 build_id" in alerts[0]
    assert store.get(row.build_key).consumed is True
    set_status.assert_not_awaited()
    app.state.broadcast_svc.broadcast_pending_changes.assert_not_awaited()
    assert gp.create_calls == []


@pytest.mark.asyncio
async def test_missing_build_id_without_running_build_times_out(tmp_path):
    store = _store(tmp_path)
    old = datetime.now(timezone.utc) - timedelta(seconds=ADOPT_GRACE_SECONDS + 60)
    row = store.save(BotBuild(
        build_key=make_build_key(PROJECT, old), project_id=PROJECT, appid=PROJECT,
        callback_token_hash=hash_token("tok"), requested_at=old,
        build_id=None, status="requested",
    ))
    alerts: list[str] = []

    async def _alert(text):
        alerts.append(text)

    app = _app(SimpleNamespace(project_id=PROJECT))
    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    assert stats["timeout"] == 1
    assert alerts and "没拿到 build_id" in alerts[0]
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
    stats = await process_open_builds(app, store=store, gp_client=_Gp(), alert_admin=_alert)

    assert stats["timeout"] == 1
    assert alerts and "长时间没有构建结果" in alerts[0]
    assert store.get(row.build_key).consumed is True


# ---------- 回调接口（同一路径） ----------

def _client_with_bot_build(tmp_path):
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock())
    bot_store = _store(tmp_path)
    app.state.bot_build_store = bot_store
    review_store = MagicMock()
    review_store.get = MagicMock(return_value=None)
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
    again = http.post(
        f"/api/review/build-callback/{row.build_key}?token={token}",
        json={"id": 12, "appid": PROJECT, "status": "succeeded"},
    )
    assert again.status_code == 401          # 重放一律无效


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
