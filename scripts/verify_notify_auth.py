"""通知接口鉴权验证：真实 KEY 通过、错误 KEY 被拒、没 KEY 被拒。

起一个服务器（dry-run，不发 Telegram），用三种 KEY 各打一次，
校验鉴权行为符合预期。用完自动关掉。

用法：
    python scripts/verify_notify_auth.py
"""
from __future__ import annotations

import os
import secrets
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import env_paths  # noqa: E402

from src.config import load_config  # noqa: E402
from src.sheets.auth import make_gspread_client  # noqa: E402
from src.sheets.mapping_repo import MappingRepo  # noqa: E402
from src.sheets.repo import SheetRepo  # noqa: E402
from src.store.notify_log import NotifyLog  # noqa: E402
from src.web.app import create_app  # noqa: E402
from src.web.cache import ProjectCache  # noqa: E402


class CapturingBot:
    async def send_message(self, chat_id, text) -> None:
        pass


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    print(f"      {env_paths.describe()}")
    cfg = load_config(env_paths.secrets_path(), env_paths.sheets_path())
    env_paths.use_server_config(cfg)
    real_key = (getattr(cfg, "notify_api_key", "") or "").strip()
    if not real_key:
        print("[FAIL] 配置里没有 notify_api_key —— 先跑 scripts/gen_notify_key.py")
        return 1
    print(f"[config] notify_api_key 已配，长度 {len(real_key)}")

    client = make_gspread_client(cfg.google_service_account_json)
    projects = SheetRepo(client).fetch_all(cfg.spreadsheets)
    mappings = MappingRepo(client).load_all()

    store = MagicMock()
    db_path = ROOT / "data" / "notify_auth_test.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()
    store.db_path = db_path

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None,
                     notify_log=NotifyLog(db_path))
    app.state.bot_service = CapturingBot()
    cache = ProjectCache()
    cache.replace(projects)
    app.state.cache = cache
    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=mappings)
    app.state.mapping_repo = mapping_repo

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    payload = {"project_id": "WW-001", "apk_url": "https://x/y.apk",
               "notify_id": "auth-check"}

    cases = [
        ("真实 KEY (Bearer)", {"Authorization": f"Bearer {real_key}"}, 200),
        ("真实 KEY (X-API-Key)", {"X-API-Key": real_key}, 200),
        ("错误 KEY", {"Authorization": "Bearer wrong-key-123"}, 401),
        ("没带 KEY", {}, 401),
    ]

    failures = 0
    print("\n" + "=" * 68)
    for label, headers, expect in cases:
        r = httpx.post(f"{base}/api/v1/notify/project", json=payload,
                       headers=headers, timeout=20)
        ok = r.status_code == expect
        mark = "OK " if ok else "FAIL"
        if not ok:
            failures += 1
        detail = r.json().get("detail", "")
        if isinstance(detail, dict):
            detail = detail.get("message", detail)
        print(f"[{mark}] {label:24} HTTP {r.status_code} (期望 {expect})  {detail}")
    print("=" * 68)

    server.should_exit = True
    if failures:
        print(f"[FAIL] {failures} 项不符合预期")
        return 1
    print("[OK] 鉴权行为全部符合预期")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
