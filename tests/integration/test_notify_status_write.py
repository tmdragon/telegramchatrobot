"""通知接口（POST /api/v1/notify/project）与状态写回的集成测试。

全部用 stub：**不发任何 Telegram 消息、不碰真实表格**。

要点：
- 成功路径：消息发到客户群之后，状态写成「对方验收中」，多群也只写一次。
- 状态写失败：接口仍回 200、客户群消息照发，并记日志 + 告警管理员群。
- 异常路径（匹配不到项目 / AD 冲突 / 发送失败 / 去重）：不改状态。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

NOTIFY_KEY = "notify-key"
CALLBACK = "https://example.test"


class FakeBot:
    def __init__(self):
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.sent))


class FakeMappingRepo:
    def __init__(self, mappings):
        self._mappings = mappings

    def load_all(self):
        return self._mappings


class FakeSheetRepo:
    def __init__(self, *, fail: bool = False):
        self.fail = fail
        self.calls: list[tuple] = []

    def update_cell(self, spreadsheet_id, sheet_name, row, col, new_value):
        self.calls.append((spreadsheet_id, sheet_name, row, col, new_value))
        if self.fail:
            raise RuntimeError("gspread quota exceeded")
        return new_value


def _project(status_raw: str = "我方制作中", *, adjust_key: str = "ADJ-1") -> Project:
    return Project(
        project_id="PRJ-1",
        project_name="Test project",
        package_name="com.example.app",
        adjust_key=adjust_key,
        status=StatusCode.MAKING,
        status_raw=status_raw,
        sheets=[SheetView(
            spreadsheet_id="ss-master",
            sheet_name="工作表1",
            fields=[
                Field(name="项目编号", value="PRJ-1", column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="状态", value=status_raw, column_index=3, row_index=2,
                      recognized_as="status"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


def _build(tmp_path, *, project=None, mappings=None, sheet_repo=None, admin_chats=None):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.notify_api_key = NOTIFY_KEY
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = ProjectCache()
    app.state.cache.replace([project or _project()])
    app.state.review_workflow.cache = app.state.cache
    app.state.bot_service = FakeBot()
    app.state.mapping_repo = FakeMappingRepo(
        mappings if mappings is not None
        else [Mapping(project_id="PRJ-1", chat_id="-1001", enabled=True)]
    )
    app.state.sheet_repo = sheet_repo if sheet_repo is not None else FakeSheetRepo()
    app.state.admin_broadcast_chats = admin_chats or ["-999"]
    app.state.notify_dedup_window_seconds = 600
    return TestClient(app), app


def _post(http, **body):
    payload = {"project_id": "PRJ-1", "apk_url": "https://example.test/a.apk"}
    payload.update(body)
    return http.post(
        "/api/v1/notify/project",
        headers={"X-API-Key": NOTIFY_KEY},
        json=payload,
    )


# ---------- 成功路径 ----------

def test_success_writes_client_review_status_once(tmp_path):
    http, app = _build(tmp_path, mappings=[
        Mapping(project_id="PRJ-1", chat_id="-1001", enabled=True),
        Mapping(project_id="PRJ-1", chat_id="-1002", enabled=True),
    ])

    response = _post(http)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["sent"] == 2
    assert body["status_updated"] is True
    # 两个群都发了消息，但状态只写一次。
    # 状态写成功后还会各播报一条状态变更（用户 2026-12-08 要求）：
    # 2 条通知 + 2 条状态变更播报 = 4 条。
    sent = app.state.bot_service.sent
    assert len(sent) == 4
    notify_msgs = [t for _, t in sent if "APK 下载地址" in t]
    status_msgs = [t for _, t in sent if "状态已更新为" in t]
    assert len(notify_msgs) == 2
    assert len(status_msgs) == 2
    assert all("对方验收中" in t for t in status_msgs)
    # 状态变更播报两个群都发（多群全部发送）
    assert sorted(c for c, t in sent if "状态已更新为" in t) == ["-1001", "-1002"]
    assert app.state.sheet_repo.calls == [("ss-master", "工作表1", 2, 3, "对方验收中")]
    project = app.state.cache.get("PRJ-1")
    assert project.status is StatusCode.CLIENT_REVIEW
    assert project.status_raw == "对方验收中"


def test_second_notify_skips_write_when_already_at_target(tmp_path):
    http, app = _build(tmp_path)
    assert _post(http, notify_id="n-1").status_code == 200
    assert len(app.state.sheet_repo.calls) == 1

    second = _post(http, notify_id="n-2")
    assert second.status_code == 200
    assert second.json()["status_updated"] is False  # 已经是目标状态，不重复写
    assert len(app.state.sheet_repo.calls) == 1


# ---------- 状态写失败：通知不受影响 ----------

def test_status_write_failure_still_returns_200_and_alerts_admin(tmp_path):
    http, app = _build(tmp_path, sheet_repo=FakeSheetRepo(fail=True))

    response = _post(http)

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["sent"] == 1
    assert body["status_updated"] is False
    # 客户群消息照发（只有这一条）
    customer = [chat for chat, _ in app.state.bot_service.sent if chat == "-1001"]
    assert customer == ["-1001"]
    # 管理员群收到告警
    alerts = [text for chat, text in app.state.bot_service.sent if chat == "-999"]
    assert len(alerts) == 1
    assert "状态写回表格失败" in alerts[0]
    assert "对方验收中" in alerts[0]
    # cache 没被误改
    assert app.state.cache.get("PRJ-1").status_raw == "我方制作中"


def test_alert_failure_does_not_break_notify(tmp_path):
    """告警通道本身挂了，也不能让通知接口报错。"""
    http, app = _build(tmp_path, sheet_repo=FakeSheetRepo(fail=True))
    bot = app.state.bot_service

    async def selective(chat_id, text, **kw):
        if chat_id == "-999":  # 只让管理员群告警失败
            raise RuntimeError("telegram down")
        bot.sent.append((chat_id, text))
        return SimpleNamespace(message_id=1)

    app.state.bot_service.send_message = selective

    response = _post(http)

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert [chat for chat, _ in bot.sent] == ["-1001"]


# ---------- 异常路径：不改状态 ----------

def test_unmatched_project_does_not_write_status(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, project_id="NOPE")

    assert response.status_code == 404
    assert app.state.sheet_repo.calls == []
    assert app.state.cache.get("PRJ-1").status_raw == "我方制作中"


def test_ad_conflict_does_not_write_status(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, ad_info="OTHER-AD")

    assert response.status_code == 409
    assert app.state.sheet_repo.calls == []
    # 客户群一条都没发（冲突时只告警管理员群）
    assert [chat for chat, _ in app.state.bot_service.sent] == ["-999"]


def test_telegram_send_failure_does_not_write_status(tmp_path):
    http, app = _build(tmp_path)

    async def boom(chat_id, text, **kw):
        raise RuntimeError("Forbidden")

    app.state.bot_service.send_message = boom

    response = _post(http)

    assert response.status_code == 502
    assert app.state.sheet_repo.calls == []


def test_deduped_notification_does_not_write_status(tmp_path):
    """去重命中 = 这轮没发消息，也就不改状态。"""
    http, app = _build(tmp_path)
    assert _post(http, notify_id="same").status_code == 200
    calls_after_first = len(app.state.sheet_repo.calls)

    second = _post(http, notify_id="same")

    assert second.status_code == 200
    assert second.json()["deduped"] is True
    assert len(app.state.sheet_repo.calls) == calls_after_first


def test_project_without_group_does_not_write_status(tmp_path):
    http, app = _build(tmp_path, mappings=[])

    response = _post(http)

    assert response.status_code == 404
    assert app.state.sheet_repo.calls == []
