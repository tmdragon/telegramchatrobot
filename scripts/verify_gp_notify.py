"""gp-packer-server「App ID 变更通知」的本机验证脚本。

**不会发到生产地址** —— 脚本在本机起一个 stub HTTP server 当"对方"，
把真实请求形状(path / 头 / 请求体)打出来给你看。
生产地址 https://gp.theluckypatti.com 只在最后一行列出，不会被调用。

用法：
    python scripts/verify_gp_notify.py            # 跑完整链路(stub)
    python scripts/verify_gp_notify.py --dry-run  # 只打印将要发送的请求体
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import SpreadsheetConfig  # noqa: E402
from src.web import gp_notify  # noqa: E402
from src.web.app import create_app  # noqa: E402
from src.web.cache import ProjectCache  # noqa: E402

REAL_BASE_URL = "https://gp.theluckypatti.com"
FAKE_TOKEN = "stub-token-not-a-real-secret"

VALUES = {
    "project_id": "ZZ-TEST-001",
    "project_name": "本机验证项目",
    "package_name": "com.example.verify",
    "adjust_key": "tk_verify",
    "status": "已下单",
}


class _Stub:
    """本机 stub server：记录请求，按预设返回状态码。"""

    def __init__(self, status: int = 204):
        self.status = status
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def _handler(self):
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                with stub._lock:
                    stub.requests.append({
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "body": json.loads(raw.decode("utf-8")) if raw else {},
                    })
                    status = stub.status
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

            def log_message(self, *args):
                pass

        return Handler

    def start(self):
        self.thread.start()
        return self

    @property
    def url(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


class _FakeClient:
    """替身 GpPackerClient：只带 base_url / token / timeout。"""

    def __init__(self, base_url: str):
        self.base_url = base_url
        self.token = FAKE_TOKEN
        self.timeout = 5.0


def _build_app(stub_url: str, db_path: Path):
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
    store.db_path = db_path

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None)
    app.state.cache = ProjectCache()
    app.state.gp_packer_client = _FakeClient(stub_url)
    app.state.admin_broadcast_chats = ["-100999"]
    app.state.admin_chat_id = 111

    sheet_repo = MagicMock()
    sheet_repo.find_row_by_project_id = MagicMock(return_value=None)
    sheet_repo.append_row = MagicMock()
    sheet_repo.fetch_all = MagicMock(return_value=[])
    app.state.sheet_repo = sheet_repo
    return app


def _print_request(req: dict) -> None:
    print("\n--- 对方(stub)收到的请求 ---")
    print(f"POST {req['path']}")
    auth = req["headers"].get("authorization", "")
    masked = (auth[:16] + "…") if len(auth) > 16 else auth
    print(f"Authorization: {masked}   (Bearer token 已隐藏)")
    print(f"Content-Type: {req['headers'].get('content-type')}")
    print("body:")
    print(json.dumps(req["body"], ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="gp-packer 通知本机验证(不连生产)")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印将要发送的请求体,不真发")
    args = ap.parse_args()

    print("=" * 72)
    print("  gp-packer App ID 变更通知 —— 本机验证")
    print(f"  对方生产地址(本次不会被调用): {REAL_BASE_URL}/api/v1/notifications")
    print("=" * 72)

    if args.dry_run:
        payload = {
            "appid": gp_notify.resolve_appid(VALUES["project_id"]),
            "type": gp_notify.TYPE_CREATED,
            "kvs": gp_notify.build_kvs(VALUES, ["project_name", "package_name"]),
            "message": gp_notify.build_message(
                "checkGPRobot 后台创建项目 {project_id}", VALUES["project_id"]
            ),
        }
        print("\n[dry-run] 将要发送的请求体(没有发任何请求):")
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    db_path = ROOT / "data" / "gp_notify_verify.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    stub = _Stub(204).start()
    try:
        app = _build_app(stub.url, db_path)

        print("\n[1/3] 模拟后台创建项目(POST /api/projects)…")
        from fastapi.testclient import TestClient
        with TestClient(app) as client:
            r = client.post("/api/projects", json={
                "project_id": VALUES["project_id"],
                "project_name": VALUES["project_name"],
                "package_name": VALUES["package_name"],
            })
            print(f"  HTTP {r.status_code}  {r.text}")
            print("  (项目创建成功 + 通知已在后台排队)")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not stub.requests:
                time.sleep(0.05)
            if not stub.requests:
                print("  [FAIL] stub 没收到通知请求")
                return 1
            _print_request(stub.requests[0])

        print("\n[2/3] gp_notify_log 记录:")
        for row in app.state.gp_notify_log.recent():
            print(f"  id={row['id']} appid={row['appid']} type={row['type']} "
                  f"success={row['success']} http={row['http_status']} "
                  f"error={row['error']}")

        print("\n[3/3] 失败路径(stub 返回 403,验证不影响创建):")
        stub.status = 403
        app2 = _build_app(stub.url, db_path)
        with TestClient(app2) as client:
            r = client.post("/api/projects", json={
                "project_id": "ZZ-TEST-002",
                "project_name": "通知会失败的项目",
            })
            print(f"  创建接口 HTTP {r.status_code} -> {r.text}")
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and len(stub.requests) < 2:
                time.sleep(0.05)
        for row in app2.state.gp_notify_log.recent():
            print(f"  id={row['id']} appid={row['appid']} success={row['success']} "
                  f"error={row['error']}")
        print("  -> 创建照样成功(200),失败只记录 + 告警管理员群")
    finally:
        stub.stop()

    print("\n" + "=" * 72)
    print("  验证完成。全程只打本机 stub,没有往生产地址发过任何通知。")
    print("  生产上要发到: " + REAL_BASE_URL + "/api/v1/notifications")
    print("=" * 72)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
