"""通知接口的「包名一致性校验」集成测试（POST /api/v1/notify/project）。

全部用 stub：**不发任何 Telegram 消息、不碰真实表格**（bot 是 FakeBot，
sheet_repo 是 FakeSheetRepo）。

要点：
- 包名一致 → 既有流程完全不变（发客户群 + 写「对方验收中」）。
- 包名不一致 → 不发客户群、不写状态，只告警管理员群，接口仍回 200。
- 对方没传包名 → 照旧发送，响应标明 skipped（不打断对方流程）。
- 后台没登记包名 → 照旧发送 + 告警管理员群去补表。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

NOTIFY_KEY = "notify-key"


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
    def __init__(self):
        self.calls: list[tuple] = []

    def update_cell(self, spreadsheet_id, sheet_name, row, col, new_value):
        self.calls.append((spreadsheet_id, sheet_name, row, col, new_value))
        return new_value


def _project(*, package_name="com.example.app", project_id="PRJ-1") -> Project:
    return Project(
        project_id=project_id,
        project_name="Test project",
        package_name=package_name,
        adjust_key="ADJ-1",
        status=StatusCode.MAKING,
        status_raw="我方制作中",
        sheets=[SheetView(
            spreadsheet_id="ss-master",
            sheet_name="工作表1",
            fields=[
                Field(name="项目编号", value=project_id, column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="状态", value="我方制作中", column_index=3, row_index=2,
                      recognized_as="status"),
            ],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


def _build(tmp_path, *, project=None, mappings=None):
    store = Store(tmp_path / "pkg.db")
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
    app.state.sheet_repo = FakeSheetRepo()
    app.state.admin_broadcast_chats = ["-999"]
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


def _customer(app):
    return [t for chat, t in app.state.bot_service.sent if chat == "-1001"]


def _admin(app):
    return [t for chat, t in app.state.bot_service.sent if chat == "-999"]


# ---------- 一致：流程完全不变 ----------

def test_matching_package_name_keeps_existing_flow(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, package_name="com.example.app")

    assert response.status_code == 200
    body = response.json()
    assert body["package_check"] == "match"
    assert body["sent"] == 1
    assert body["status_updated"] is True
    assert len(_customer(app)) == 2  # 通知 + 状态变更播报
    assert any("APK 下载地址" in t for t in _customer(app))
    assert app.state.sheet_repo.calls == [
        ("ss-master", "工作表1", 2, 3, "对方验收中")
    ]
    assert _admin(app) == []


def test_matching_package_name_with_whitespace_keeps_flow(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, package_name="  com.example.app  ")

    assert response.status_code == 200
    assert response.json()["package_check"] == "match"
    assert response.json()["sent"] == 1


# ---------- 不一致：拦住 ----------

def test_mismatch_blocks_customer_group_and_status(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, package_name="com.other.wrong")

    # 对对方仍回 2xx，不打断对方流程
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["verified"] is False
    assert body["package_check"] == "mismatch"
    assert body["sent"] == 0
    assert body["chat_ids"] == []
    assert body["expected_package_name"] == "com.example.app"
    assert body["request_package_name"] == "com.other.wrong"
    assert body["admin_alerted"] is True
    assert "not sent to customer groups" in body["detail"]

    # 客户群一条都没发（更没有状态变更播报），状态也没写
    assert _customer(app) == []
    assert app.state.sheet_repo.calls == []
    assert app.state.cache.get("PRJ-1").status_raw == "我方制作中"


def test_mismatch_alerts_admin_group_with_both_names(tmp_path):
    http, app = _build(tmp_path)

    _post(http, package_name="com.other.wrong")

    alerts = _admin(app)
    assert len(alerts) == 1
    assert "包名不一致" in alerts[0]
    assert "未发送客户群" in alerts[0]
    assert "com.example.app" in alerts[0]   # 后台应有包名
    assert "com.other.wrong" in alerts[0]   # 对方实际包名
    assert "PRJ-1" in alerts[0]
    assert "https://example.test/a.apk" in alerts[0]


def test_mismatch_is_case_sensitive(tmp_path):
    """包名按原样比较：只差大小写也算不一致。"""
    http, app = _build(tmp_path)

    response = _post(http, package_name="com.Example.App")

    assert response.json()["package_check"] == "mismatch"
    assert _customer(app) == []
    assert app.state.sheet_repo.calls == []


def test_mismatch_does_not_swallow_retries(tmp_path):
    """被拦下的通知不写成功记录：对方改对了重发，同一个 notify_id 仍能发出去。"""
    http, app = _build(tmp_path)

    first = _post(http, notify_id="build-1", package_name="com.other.wrong")
    assert first.json()["package_check"] == "mismatch"

    second = _post(http, notify_id="build-1", package_name="com.example.app")
    assert second.status_code == 200
    assert second.json()["package_check"] == "match"
    assert second.json()["sent"] == 1
    assert second.json()["deduped"] is False


def test_mismatch_alert_is_deduped_within_window(tmp_path):
    """同一条不一致通知反复重试，不会把管理员群刷屏。"""
    http, app = _build(tmp_path)

    _post(http, package_name="com.other.wrong")
    _post(http, notify_id="retry-2", package_name="com.other.wrong")

    assert len(_admin(app)) == 1


def test_mismatch_when_project_has_no_group_still_reports_mismatch(tmp_path):
    """项目没配客户群时也先报包名不一致（不让 404 把真正的问题盖掉）。"""
    http, app = _build(tmp_path, mappings=[])

    response = _post(http, package_name="com.other.wrong")

    assert response.status_code == 200
    assert response.json()["package_check"] == "mismatch"


# ---------- 无从校验：不拦截 ----------

def test_missing_package_name_is_skipped_and_flow_unchanged(tmp_path):
    """对方没传包名 → 照旧发（不打断对方），响应如实标明没校验。"""
    http, app = _build(tmp_path)

    response = _post(http)

    assert response.status_code == 200
    body = response.json()
    assert body["package_check"] == "skipped"
    assert body["sent"] == 1
    assert body["status_updated"] is True
    assert len(_customer(app)) == 2
    assert _admin(app) == []


def test_blank_package_name_is_skipped(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, package_name="   ")

    assert response.json()["package_check"] == "skipped"
    assert response.json()["sent"] == 1


def test_project_without_package_name_is_unverifiable_and_alerts(tmp_path):
    """后台没登记包名 → 不猜、不拦，照旧发，但告警管理员群去补表。"""
    http, app = _build(tmp_path, project=_project(package_name=None))

    response = _post(http, package_name="com.anything")

    assert response.status_code == 200
    body = response.json()
    assert body["package_check"] == "unverifiable"
    assert body["sent"] == 1
    alerts = _admin(app)
    assert len(alerts) == 1
    assert "包名无法校验" in alerts[0]


# ---------- 既有行为未被改动 ----------

def test_unmatched_project_still_404(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, project_id="NOPE", package_name="com.example.app")

    assert response.status_code == 404
    assert app.state.sheet_repo.calls == []


def test_ad_conflict_still_409(tmp_path):
    http, app = _build(tmp_path)

    response = _post(http, ad_info="OTHER-AD", package_name="com.example.app")

    assert response.status_code == 409
    assert app.state.sheet_repo.calls == []


def test_missing_key_still_401(tmp_path):
    http, _ = _build(tmp_path)

    response = http.post(
        "/api/v1/notify/project",
        json={"project_id": "PRJ-1", "apk_url": "https://example.test/a.apk"},
    )

    assert response.status_code == 401


def test_dedup_window_still_works(tmp_path):
    http, app = _build(tmp_path)

    first = _post(http, notify_id="same", package_name="com.example.app")
    second = _post(http, notify_id="same", package_name="com.example.app")

    assert first.json()["deduped"] is False
    assert second.json()["deduped"] is True
    assert second.json()["sent"] == 0
