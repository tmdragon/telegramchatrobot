"""真实环境端到端验证（真实 Sheets + 真实项目 + 替身 bot）。

用真实 Google Sheets 数据（233 个真实项目、209 条真实映射）驱动通知接口，
走完整 HTTP 链路，bot 用替身接住"发出去的消息"——**不碰真实群**。

覆盖四条路径：
- 正常通知（按项目编号）→ 发到该项目真实客户群
- 匹配不到项目 → 告警管理员群（真实管理群 chat_id 来自 scheduler.yaml）
- AD 冲突（老客户端多传 ad_info 且不一致）→ 不发客户群，只告警管理员群
- 只传包名不传项目编号 → 400，且一条消息都不发

用法：
    python scripts/verify_notify_real_e2e.py
"""
from __future__ import annotations

import asyncio
import os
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

from src.bot.notify_templates import render_notify_message  # noqa: E402
from src.config import load_config  # noqa: E402
from src.sheets.auth import make_gspread_client  # noqa: E402
from src.sheets.mapping_repo import MappingRepo  # noqa: E402
from src.sheets.repo import SheetRepo  # noqa: E402
from src.store.notify_log import NotifyLog  # noqa: E402
from src.web.app import create_app  # noqa: E402
from src.web.cache import ProjectCache  # noqa: E402

CAPTURED: list[tuple[str, str]] = []
NOTIFY_KEY = "real-e2e-key"


class FakeBotService:
    """替身 BotService：记录发出去的消息，不真发。"""

    async def send_message(self, chat_id, text):
        CAPTURED.append((str(chat_id), text))


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def build_app(cfg, projects, mappings, db_path: Path):
    store = MagicMock()
    store.db_path = db_path

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None,
                     notify_log=NotifyLog(db_path))
    app.state.bot_service = FakeBotService()

    cache = ProjectCache()
    cache.replace(projects)
    app.state.cache = cache

    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=mappings)
    app.state.mapping_repo = mapping_repo
    return app


async def main() -> int:
    print(f"      {env_paths.describe()}")
    cfg = load_config(env_paths.secrets_path(), env_paths.sheets_path())
    env_paths.use_server_config(cfg)
    # 通知接口自己的 KEY（生产配置里还没配，这里只为验证）
    cfg.notify_api_key = NOTIFY_KEY

    # 真实管理员群（来自 scheduler.yaml）
    from src.scheduler.config import load_scheduler_config
    sched_path = env_paths.scheduler_path()
    admin_chats = load_scheduler_config(sched_path).admin_broadcast_chats \
        if sched_path else []
    print(f"[real] 管理员群(admin_broadcast_chats): {admin_chats}")

    client = make_gspread_client(cfg.google_service_account_json)
    projects = SheetRepo(client).fetch_all(cfg.spreadsheets)
    mappings = MappingRepo(client).load_all()
    print(f"[real] 真实项目 {len(projects)} 个 / 映射 {len(mappings)} 条")

    # 选一个真实且有启用群的项目
    target = None
    for p in projects:
        if any(m.project_id == p.project_id and m.enabled and m.chat_id
               for m in mappings):
            target = p
            break
    if target is None:
        print("[real] 没有可用项目，退出")
        return 1
    target_chats = sorted({m.chat_id for m in mappings
                           if m.project_id == target.project_id
                           and m.enabled and m.chat_id})
    print(f"[real] 目标项目 {target.project_id} → 客户群 {target_chats}")
    print(f"[real] 该项目表里 ADJUST KEY = {target.adjust_key!r}")

    db_path = env_paths.app_dir() / "data" / "real_e2e.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if db_path.exists():
        db_path.unlink()

    app = build_app(cfg, projects, mappings, db_path)
    # 管理员群用真实配置里的 chat_id
    app.state.admin_broadcast_chats = list(admin_chats)
    app.state.admin_chat_id = int(cfg.admin_chat_id or 0)

    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                           log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    headers = {"Authorization": f"Bearer {NOTIFY_KEY}"}

    # 场景 1: 正常通知（真实项目 → 真实客户群 chat_id）
    CAPTURED.clear()
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": target.project_id,
                         "apk_url": "https://cdn.example.com/real.apk",
                         "machine_configured": True,
                         "notify_id": "real-e2e-1"},
                   headers=headers, timeout=20)
    body = r.json()
    print(f"\n[场景1 正常通知] HTTP {r.status_code} "
          f"project={body.get('project_id')} sent={body.get('sent')} "
          f"chat_ids={body.get('chat_ids')}")
    normal_chats = [c for c, _ in CAPTURED]
    normal_text = CAPTURED[0][1] if CAPTURED else ""

    # 场景 2: AD 冲突（用错的 AD）—— 只应到管理群
    CAPTURED.clear()
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": target.project_id,
                         "apk_url": "https://cdn.example.com/real.apk",
                         "ad_info": "definitely_wrong_ad_key"},
                   headers=headers, timeout=20)
    body = r.json()
    print(f"\n[场景2 AD 冲突] HTTP {r.status_code} detail={body.get('detail')}")
    print(f"[场景2] 捕获消息群: {[c for c, _ in CAPTURED]}")
    ad_conflict_chats = [c for c, _ in CAPTURED]
    ad_conflict_text = CAPTURED[0][1] if CAPTURED else ""

    # 场景 3: 匹配不到项目 —— 只应到管理群
    CAPTURED.clear()
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"project_id": "NOT-A-REAL-PROJECT-999",
                         "apk_url": "https://cdn.example.com/real.apk"},
                   headers=headers, timeout=20)
    body = r.json()
    print(f"\n[场景3 匹配不到] HTTP {r.status_code} detail={body.get('detail')}")
    print(f"[场景3] 捕获消息群: {[c for c, _ in CAPTURED]}")
    unmatched_chats = [c for c, _ in CAPTURED]
    unmatched_text = CAPTURED[0][1] if CAPTURED else ""

    # 场景 4: 只传包名不传项目编号 —— 应 400，且一条消息都不发
    CAPTURED.clear()
    r = httpx.post(f"{base}/api/v1/notify/project",
                   json={"package_name": target.package_name,
                         "apk_url": "https://cdn.example.com/real.apk"},
                   headers=headers, timeout=20)
    body = r.json()
    print(f"\n[场景4 只传包名] HTTP {r.status_code} detail={body.get('detail')}")
    print(f"[场景4] 捕获消息群: {[c for c, _ in CAPTURED]}")
    pkg_only_status = r.status_code
    pkg_only_detail = body.get("detail")
    pkg_only_chats = [c for c, _ in CAPTURED]

    server.should_exit = True
    thread.join(timeout=10)

    print("\n" + "=" * 70)
    print(">>> 场景1 正常通知（客户群）")
    print(normal_text)
    print("\n>>> 场景2 AD 冲突告警（管理群）")
    print(ad_conflict_text)
    print("\n>>> 场景3 匹配不到告警（管理群）")
    print(unmatched_text)
    print("=" * 70)

    # --- 断言 ---
    admin = set(admin_chats)
    customer = set(target_chats)

    def _fail(msg):
        print(f"[FAIL] {msg}")
        return 1

    # 场景 2/3：告警只到管理群，客户群零消息
    for label, chats in (("AD 冲突", ad_conflict_chats),
                         ("匹配不到", unmatched_chats)):
        if not chats:
            return _fail(f"{label} 场景没有发出任何告警")
        if set(chats) & customer:
            return _fail(f"{label} 场景客户群 {customer} 收到了告警（不应该）")
        if not set(chats) <= admin:
            return _fail(f"{label} 场景告警发到了非管理群: {chats}")

    # 场景 1/4：正常通知应到客户群；只传包名应 400 且零消息
    if not set(normal_chats) & customer:
        return _fail(f"正常通知没有发到客户群: {normal_chats}")
    if set(normal_chats) & admin:
        return _fail(f"正常通知不应发到管理群: {normal_chats}")
    if pkg_only_status != 400 or pkg_only_detail != "project_id is required":
        return _fail(f"只传包名应返回 400 project_id is required, "
                     f"实际 {pkg_only_status} {pkg_only_detail}")
    if pkg_only_chats:
        return _fail(f"只传包名不应发出任何消息: {pkg_only_chats}")

    # 告警文案必须带上排查所需信息
    assert "r3v14pzwpt6o" in ad_conflict_text and \
        "definitely_wrong_ad_key" in ad_conflict_text, "AD 冲突告警缺关键信息"
    assert "NOT-A-REAL-PROJECT-999" in unmatched_text, "匹配不到告警缺编号"

    print(f"\n[assert OK]")
    print(f"  场景2/3 告警只到管理群 {admin}，客户群 {customer} 零消息 ✓")
    print(f"  场景1 正常通知到客户群 {sorted(set(normal_chats) & customer)} ✓")
    print(f"  场景4 只传包名 → 400 project_id is required，零消息 ✓")
    print(f"  告警文案包含后台 AD 值、调用方 AD 值、查询编号 ✓")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
