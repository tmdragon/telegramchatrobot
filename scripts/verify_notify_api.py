"""通知接口的真实运行验证脚本（人工跑，非 pytest）。

起一个真的 uvicorn 实例（127.0.0.1 随机端口），用真的 HTTP 请求打通知接口，
用一个替身 BotService 捕获"发出去的消息"，把消息全文打印出来。

用法：
    python scripts/verify_notify_api.py

真实 Telegram 群发送需要真 bot token + 真群 id，本脚本不碰真环境：
它验证的是「HTTP 接口 → 项目匹配 → 消息渲染 → 按项目群投递」这条链路，
bot 那一环用替身接住。真实 bot 的 send_message 是同一条路径。
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import httpx
import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.models.project import Mapping, Project  # noqa: E402
from src.store.notify_log import NotifyLog  # noqa: E402
from src.web.app import create_app  # noqa: E402
from src.web.cache import ProjectCache  # noqa: E402

KEY = "verify-notify-key"
CAPTURED: list[tuple[str, str]] = []


class FakeBotService:
    """替身 BotService：记录 send_message 的 (chat_id, text)。

    send_message 必须是 async —— 路由层 await 它，跟真 BotService 同签名。
    """

    async def send_message(self, chat_id, text):
        CAPTURED.append((str(chat_id), text))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_app(db_path: Path):
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 0
    cfg.spreadsheets = []
    cfg.public_api_key = ""
    cfg.notify_api_key = KEY
    cfg.notify_dedup_window_seconds = 600

    store = MagicMock()
    store.db_path = db_path

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None,
                     notify_log=NotifyLog(db_path))
    # bot 替身挂在 state 上（路由层只看 app.state.bot_service）
    app.state.bot_service = FakeBotService()

    cache = ProjectCache()
    cache.replace([
        Project(project_id="WW-001", project_name="塔防",
                package_name="com.gggame.towerup", adjust_key="tk_abc123"),
        Project(project_id="WW-002", project_name="拼图",
                package_name="com.gggame.puzzle", adjust_key="tk_zzz999"),
    ])
    app.state.cache = cache
    # 管理员群(内部管理群)——匹配不到项目 / AD 冲突时告警到这里
    app.state.admin_broadcast_chats = ["-100ADMIN01"]
    app.state.admin_chat_id = 111

    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=[
        Mapping(project_id="WW-001", chat_id="-1001111111", enabled=True),
        Mapping(project_id="WW-001", chat_id="-1002222222", enabled=True),
        Mapping(project_id="WW-002", chat_id="-1003333333", enabled=True),
    ])
    app.state.mapping_repo = mapping_repo
    return app


def main() -> int:
    port = _free_port()
    db_path = Path(__file__).resolve().parents[1] / "data" / "verify_notify.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    app = build_app(db_path)
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)
    else:
        print("[FAIL] server did not come up")
        return 1

    headers = {"Authorization": f"Bearer {KEY}"}
    payload = {
        "project_id": "WW-001",
        "apk_url": "https://cdn.example.com/builds/WW-001/app-release.apk",
        "ad_info": "tk_abc123",
        "machine_configured": True,
        "notify_id": "build-verify-001",
        "note": "第三版包",
    }

    results = {}

    # 1) 正常通知
    r = httpx.post(f"{base}/api/v1/notify/project", json=payload,
                   headers=headers, timeout=10)
    results["正常通知"] = (r.status_code, r.json())

    # 2) 同一 notify_id 重复投递 → 去重
    r = httpx.post(f"{base}/api/v1/notify/project", json=payload,
                   headers=headers, timeout=10)
    results["重复投递(同 notify_id)"] = (r.status_code, r.json())

    # 3) 匹配不到
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": "ZZZ-999", "apk_url": "https://x/y.apk"},
                   headers=headers, timeout=10)
    results["匹配不到"] = (r.status_code, r.json())

    # 4) 匹配到多个
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": "WW-00", "apk_url": "https://x/y.apk"},
                   headers=headers, timeout=10)
    results["匹配到多个"] = (r.status_code, r.json())

    # 5) 没带 KEY
    r = httpx.post(f"{base}/api/v1/notify/project", json=payload, timeout=10)
    results["没带 KEY"] = (r.status_code, r.json())

    # 6) 只传包名不传项目编号 → 400（对外契约：项目编号必填）
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"package_name": "com.gggame.puzzle",
                         "apk_url": "https://cdn.example.com/puzzle.apk"},
                   headers=headers, timeout=10)
    results["只传包名(应400)"] = (r.status_code, r.json())

    # 7) AD 冲突 → 不发客户群，只告警管理员群
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": "WW-001",
                         "apk_url": "https://cdn.example.com/app.apk",
                         "ad_info": "wrong_ad_key"},
                   headers=headers, timeout=10)
    results["AD 冲突(不发客户群)"] = (r.status_code, r.json())

    server.should_exit = True
    thread.join(timeout=10)

    print("=" * 70)
    print(f"[server] http://127.0.0.1:{port}  (真实 uvicorn + 真实 HTTP 请求)")
    print("=" * 70)
    for name, (code, body) in results.items():
        print(f"\n--- {name}: HTTP {code}")
        print(json.dumps(body, ensure_ascii=False, indent=2)[:900])

    print("\n" + "=" * 70)
    print(f"[bot 替身] 捕获到 {len(CAPTURED)} 条消息")
    for chat_id, text in CAPTURED:
        print(f"\n>>> chat_id={chat_id}\n{text}")
    print("=" * 70)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
