"""gp-packer-server「App ID 变更通知」的测试。

全部打本机 stub server(127.0.0.1),**不连生产地址** —— 生产会记审计日志。
覆盖:请求形状、204 成功、403 不重试+告警、429 退避重试、
以及"创建项目成功 → 自动发通知"这条链路。
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from src.config import SpreadsheetConfig
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web import gp_notify


class _Stub:
    """本机 stub：记录收到的请求，按预设顺序返回状态码。"""

    def __init__(self, statuses=(204,)):
        self.requests: list[dict] = []
        self.statuses = list(statuses)
        self._lock = threading.Lock()
        handler = _make_handler(self)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def start(self) -> "._Stub":
        self.thread.start()
        return self

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def next_status(self) -> int:
        with self._lock:
            if len(self.statuses) > 1:
                return self.statuses.pop(0)
            return self.statuses[0]

    def wait_request(self, timeout: float = 10.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.requests:
                return self.requests[0]
            time.sleep(0.05)
        raise AssertionError("stub 没有收到通知请求")

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def _make_handler(stub: "_Stub"):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try:
                body = json.loads(raw.decode("utf-8")) if raw else {}
            except Exception:  # noqa: BLE001
                body = {"_raw": raw.decode("utf-8", "replace")}
            stub.requests.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })
            status = stub.next_status()
            if status == 204:
                self.send_response(204)
                self.end_headers()
                return
            payload = json.dumps({"detail": "forbidden"}).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, *args):  # 静音
            pass

    return Handler


class _FakeClient:
    """替身 GpPackerClient：只提供 send_notification 用到的三个属性。"""

    def __init__(self, base_url: str, token: str = "stub-token"):
        self.base_url = base_url
        self.token = token
        self.timeout = 5.0


def _app(tmp_path: Path, *, client=None, bot=None):
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = [SpreadsheetConfig(id="sheet-id", name="Master", role="master")]
    cfg.public_api_key = ""
    cfg.notify_api_key = ""
    cfg.gp_packer_notify_enabled = True
    cfg.gp_packer_notify_kvs_fields = ["project_name", "package_name"]
    cfg.gp_packer_notify_message = "checkGPRobot 后台创建项目 {project_id}"

    store = MagicMock()
    store.db_path = tmp_path / "gp_notify.db"

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=bot)
    app.state.cache = ProjectCache()
    app.state.gp_packer_client = client
    app.state.admin_broadcast_chats = ["-100999"]
    app.state.admin_chat_id = 111

    sheet_repo = MagicMock()
    sheet_repo.find_row_by_project_id = MagicMock(return_value=None)
    sheet_repo.append_row = MagicMock()
    sheet_repo.fetch_all = MagicMock(return_value=[])
    app.state.sheet_repo = sheet_repo
    return TestClient(app), app


def _bot():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return bot


VALUES = {
    "project_id": "TEST-001",
    "project_name": "测试项目",
    "package_name": "com.test.app",
    "adjust_key": "tk_test",
    "status": "已下单",
}


# ===== 纯函数 =====

def test_build_kvs_only_keeps_configured_non_empty_fields():
    assert gp_notify.build_kvs(VALUES, ["project_name", "package_name"]) == {
        "project_name": "测试项目",
        "package_name": "com.test.app",
    }
    # 未配置的字段不进 kvs；空值也不进
    assert gp_notify.build_kvs(VALUES, ["adjust_key", "class_name"]) == {
        "adjust_key": "tk_test",
    }
    assert gp_notify.build_kvs(VALUES, []) == {}


def test_build_message_replaces_project_id():
    assert gp_notify.build_message("新建 {project_id}", "WW-001") == "新建 WW-001"
    assert gp_notify.build_message("", "WW-001") == ""


def test_resolve_appid_is_project_id_verbatim():
    assert gp_notify.resolve_appid("  MZ-M60007 ") == "MZ-M60007"


# ===== 发送 =====

def test_notification_request_shape(tmp_path):
    stub = _Stub((204,)).start()
    try:
        bot = _bot()
        _, app = _app(tmp_path, client=_FakeClient(stub.url), bot=bot)
        ok = asyncio.run(gp_notify.deliver(app, project_id="TEST-001", values=VALUES))
        assert ok is True
        req = stub.requests[0]
        assert req["path"] == "/api/v1/notifications"
        assert req["headers"]["authorization"] == "Bearer stub-token"
        assert req["headers"]["content-type"] == "application/json"
        assert req["body"] == {
            "appid": "TEST-001",
            "type": "created",
            "kvs": {"project_name": "测试项目", "package_name": "com.test.app"},
            "message": "checkGPRobot 后台创建项目 TEST-001",
        }
        # 成功不发管理员群告警
        bot.send_message.assert_not_awaited()
    finally:
        stub.stop()


def test_success_writes_log_row(tmp_path):
    stub = _Stub((204,)).start()
    try:
        _, app = _app(tmp_path, client=_FakeClient(stub.url))
        asyncio.run(gp_notify.deliver(app, project_id="TEST-001", values=VALUES))
        rows = app.state.gp_notify_log.recent()
        assert len(rows) == 1
        assert rows[0]["success"] == 1
        assert rows[0]["http_status"] == 204
        assert rows[0]["appid"] == "TEST-001"
        assert rows[0]["type"] == "created"
    finally:
        stub.stop()


def test_403_does_not_retry_and_alerts_admin_group(tmp_path):
    stub = _Stub((403,)).start()
    try:
        bot = _bot()
        _, app = _app(tmp_path, client=_FakeClient(stub.url), bot=bot)
        ok = asyncio.run(gp_notify.deliver(app, project_id="TEST-001", values=VALUES))
        assert ok is False
        # 403 是确定性错误,不重试
        assert len(stub.requests) == 1
        rows = app.state.gp_notify_log.recent()
        assert rows[0]["success"] == 0
        assert "403" in (rows[0]["error"] or "")
        # 告警发到管理员群
        bot.send_message.assert_awaited_once()
        chat_id, text = bot.send_message.await_args.args
        assert chat_id == "-100999"
        # 标题里的 - 是 MarkdownV2 保留字符，必须转义后才能发出去（2026-12-09 M2）
        assert "gp\\-packer 通知发送失败" in text
        assert "TEST-001" in text
        from tests.markdown_v2 import validate_markdown_v2

        assert not validate_markdown_v2(text), validate_markdown_v2(text)
    finally:
        stub.stop()


def test_429_retries_with_backoff_then_succeeds(tmp_path):
    stub = _Stub((429, 204)).start()
    try:
        _, app = _app(tmp_path, client=_FakeClient(stub.url))
        ok = asyncio.run(gp_notify.deliver(app, project_id="TEST-001", values=VALUES))
        assert ok is True
        assert len(stub.requests) == 2
        rows = app.state.gp_notify_log.recent()
        assert rows[0]["success"] == 1
    finally:
        stub.stop()


def test_no_client_configured_is_skipped(tmp_path):
    _, app = _app(tmp_path, client=None)
    ok = asyncio.run(gp_notify.deliver(app, project_id="TEST-001", values=VALUES))
    assert ok is False


# ===== 触发点：创建项目 =====

def test_create_project_sends_notification(tmp_path):
    stub = _Stub((204,)).start()
    try:
        client, _ = _app(tmp_path, client=_FakeClient(stub.url))
        # 用 with 打开 lifespan:后台任务要有一个活着的 event loop 才能跑完
        with client:
            r = client.post("/api/projects", json={
                "project_id": "TEST-001",
                "project_name": "测试项目",
                "package_name": "com.test.app",
            })
            assert r.status_code == 200
            assert r.json()["gp_notify"] == "scheduled"
            req = stub.wait_request()
            assert req["path"] == "/api/v1/notifications"
            assert req["body"]["appid"] == "TEST-001"
            assert req["body"]["type"] == "created"
            assert req["body"]["kvs"]["package_name"] == "com.test.app"
    finally:
        stub.stop()


def test_create_project_succeeds_even_when_notification_fails(tmp_path):
    """通知失败不能让项目创建失败 —— 创建成功是既成事实。"""
    stub = _Stub((500,)).start()
    try:
        bot = _bot()
        client, app = _app(tmp_path, client=_FakeClient(stub.url), bot=bot)
        with client:
            r = client.post("/api/projects", json={
                "project_id": "TEST-002",
                "project_name": "通知失败的项目",
                "package_name": "com.test.fail",
            })
            assert r.status_code == 200
            assert r.json()["project_id"] == "TEST-002"
            # sheet 的写入照常发生(项目确实创建了)
            app.state.sheet_repo.append_row.assert_called_once()
            # 失败被记录 + 告警
            stub.wait_request()
            deadline = time.monotonic() + 15
            rows = []
            while time.monotonic() < deadline:
                rows = app.state.gp_notify_log.recent()
                if rows and bot.send_message.await_count:
                    break
                time.sleep(0.05)
            assert rows[0]["success"] == 0
            bot.send_message.assert_awaited()
    finally:
        stub.stop()


def test_notify_disabled_skips_notification(tmp_path):
    stub = _Stub((204,)).start()
    try:
        client, app = _app(tmp_path, client=_FakeClient(stub.url))
        app.state.cfg.gp_packer_notify_enabled = False
        with client:
            r = client.post("/api/projects", json={"project_id": "TEST-003"})
            assert r.status_code == 200
            assert r.json()["gp_notify"] == "skipped"
            time.sleep(0.3)
            assert stub.requests == []
    finally:
        stub.stop()


def test_no_token_configured_reports_skipped(tmp_path):
    """没配 gp-packer token 时如实报 skipped,不能报 scheduled。"""
    stub = _Stub((204,)).start()
    try:
        client, _ = _app(tmp_path, client=None)
        with client:
            r = client.post("/api/projects", json={"project_id": "TEST-004"})
            assert r.status_code == 200
            assert r.json()["gp_notify"] == "skipped"
            time.sleep(0.3)
            assert stub.requests == []
    finally:
        stub.stop()
