"""通知接口本地测试服务器（真实 Sheets + 真实 Telegram bot，不含调度器）。

用途：让你像"外部服务器"一样调用通知接口，而不用部署到生产、
也不用启动整个 app（调度器会往真实客户群发定时播报）。

特点：
- 真实 Google Sheets 项目表 + 真实群映射表 → 匹配是真的
- 真实 bot token → 消息是真发到 Telegram（除非加 --dry-run）
- **不启动 scheduler** → 不会有定时播报/状态变更播报打客户群
- **不启动 polling** → 不会跟生产实例抢 bot（无 getUpdates 冲突）
- 监听 127.0.0.1，只监听本机

用法：
    # 演练（消息只打印，不真发）
    python scripts/serve_notify_test.py --dry-run

    # 真发（会真的发到 Telegram 群！）
    python scripts/serve_notify_test.py

脚本会打印 KEY 和可直接复制的 curl 命令。
"""
from __future__ import annotations

import argparse
import os
import secrets
import socket
import sys
from pathlib import Path
from unittest.mock import MagicMock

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
    """--dry-run 模式：只把消息打印出来，不发 Telegram。"""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []

    async def send_message(self, chat_id, text) -> None:
        self.sent.append((str(chat_id), text))
        print(f"\n[dry-run] → chat_id={chat_id}\n{text}\n", flush=True)


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def main() -> int:
    ap = argparse.ArgumentParser(description="通知接口本地测试服务器")
    ap.add_argument("--dry-run", action="store_true",
                    help="只打印消息，不真发 Telegram")
    ap.add_argument("--port", type=int, default=0, help="端口，0=随机")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--selftest", action="store_true",
                    help="起服务→自己发一次请求→打印结果→退出（不需要手动 curl）")
    args = ap.parse_args()

    # 配置：服务器读 /etc/checkgprobot/，本地读仓库 config/
    print(f"      {env_paths.describe()}")
    cfg = load_config(env_paths.secrets_path(), env_paths.sheets_path())
    env_paths.use_server_config(cfg)

    # KEY：优先用配置里真的 notify_api_key（跟生产一致），
    # 没配才随机生成一个仅本机用的临时 KEY。
    configured_key = (getattr(cfg, "notify_api_key", "") or "").strip()
    notify_key = configured_key or secrets.token_hex(16)
    cfg.notify_api_key = notify_key
    if configured_key:
        print(f"      使用配置里的 notify_api_key（{len(notify_key)} 字符）")
    else:
        print(f"      配置里没有 notify_api_key，本次用临时 KEY")

    print("[1/4] 拉真实 Sheets 数据…")
    client = make_gspread_client(cfg.google_service_account_json)
    projects = SheetRepo(client).fetch_all(cfg.spreadsheets)
    mappings = MappingRepo(client).load_all()
    print(f"      项目 {len(projects)} 个 / 映射 {len(mappings)} 条")

    # bot：dry-run 用捕获器；真发模式用真实 BotService（只 init，不 polling）
    bot_service = None
    if args.dry_run:
        bot_service = CapturingBot()
        print("      [dry-run] 消息只打印，不发 Telegram")
    else:
        import asyncio

        from src.bot.service import BotService

        async def _init_bot():
            svc = BotService()
            # init() 只做 getMe 校验 + 构造 Application，不 polling
            await svc.init(cfg.telegram_bot_token)
            return svc

        bot_service = asyncio.run(_init_bot())
        print(f"      bot 已就绪（@{bot_service.username}），不会 polling")

    # 组装 app：bot_service 传 None 让 lifespan 不启动 bot/scheduler
    store = MagicMock()
    db_path = ROOT / "data" / "notify_test.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    # 每次从干净状态开始：否则上次的去重记录会让本次"正常通知"被跳过，
    # 告警也会被去重掉（admin_alerted=false），看起来像坏了。
    if db_path.exists():
        db_path.unlink()
    store.db_path = db_path

    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=None,
                     notify_log=NotifyLog(db_path))
    app.state.bot_service = bot_service

    cache = ProjectCache()
    cache.replace(projects)
    app.state.cache = cache

    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=mappings)
    app.state.mapping_repo = mapping_repo

    # 管理员群（告警目标）
    from src.scheduler.config import load_scheduler_config
    sched_path = env_paths.scheduler_path()
    if sched_path is None:
        app.state.admin_broadcast_chats = []
        app.state.admin_chat_id = int(cfg.admin_chat_id or 0)
        print("      找不到 scheduler.yaml，管理员群告警不可用")
    else:
        sched = load_scheduler_config(sched_path)
        app.state.admin_broadcast_chats = list(sched.admin_broadcast_chats)
        app.state.admin_chat_id = int(cfg.admin_chat_id or 0)
        print(f"      管理员群(告警目标): {app.state.admin_broadcast_chats}")

    port = args.port or _free_port()
    print("[2/4] 启动 HTTP 服务…")

    from threading import Thread
    server = uvicorn.Server(uvicorn.Config(app, host=args.host, port=port,
                                           log_level="warning"))
    Thread(target=server.run, daemon=True).start()

    import time

    import httpx
    base = f"http://{args.host}:{port}"
    for _ in range(100):
        try:
            if httpx.get(f"{base}/health", timeout=1).status_code == 200:
                break
        except Exception:
            time.sleep(0.1)

    # 挑一个真实且有启用群的项目，给出可直接复制的 curl
    sample = None
    for p in projects:
        if any(m.project_id == p.project_id and m.enabled and m.chat_id
               for m in mappings):
            sample = p
            break

    print("[3/4] 就绪")
    print("=" * 72)
    print(f"  地址: {base}/api/v1/notify/project")
    print(f"  KEY : {notify_key}")
    print("=" * 72)
    if sample is not None:
        chats = sorted({m.chat_id for m in mappings
                        if m.project_id == sample.project_id
                        and m.enabled and m.chat_id})
        print(f"\n示例项目 {sample.project_id}（{sample.project_name}）→ 群 {chats}\n")
        print("curl 命令（复制粘贴即可）：")
        print(f"""curl -sS -X POST "{base}/api/v1/notify/project" \\
  -H "Authorization: Bearer {notify_key}" \\
  -H "Content-Type: application/json" \\
  -d '{{
    "project_id": "{sample.project_id}",
    "apk_url": "https://cdn.example.com/{sample.project_id}/app.apk",
    "machine_configured": true,
    "notify_id": "manual-test-1"
  }}'""")
        print("\n（把 project_id 换成别的项目号，就能测那个项目的群）")
    print("\n[4/4] 服务运行中，Ctrl+C 停止")
    print("=" * 72)

    if args.selftest:
        _selftest(base, notify_key, sample, mappings)
        server.should_exit = True
        return 0

    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        print("\n停止")
    return 0


def _selftest(base: str, key: str, sample, mappings) -> None:
    """自己发请求并验证，省得手动 curl。"""
    import httpx

    headers = {"Authorization": f"Bearer {key}"}
    print("\n" + "=" * 72)
    print("[selftest] 发请求中…")
    print("=" * 72)

    # 1) 正常通知
    payload = {
        "project_id": sample.project_id,
        "apk_url": f"https://cdn.example.com/{sample.project_id}/app.apk",
        "machine_configured": True,
        "notify_id": "selftest-1",
    }
    r = httpx.post(f"{base}/api/v1/notify/project", json=payload,
                   headers=headers, timeout=30)
    print(f"\n--- 正常通知: HTTP {r.status_code}")
    print(r.text[:600])

    # 2) 重复投递（同一 notify_id）
    r2 = httpx.post(f"{base}/api/v1/notify/project", json=payload,
                    headers=headers, timeout=30)
    b2 = r2.json()
    print(f"\n--- 重复投递: HTTP {r2.status_code} deduped={b2.get('deduped')} "
          f"sent={b2.get('sent')}")

    # 3) 匹配不到 → 应告警管理员群
    r3 = httpx.post(f"{base}/api/v1/notify/project",
                    json={"project_id": "NOT-A-REAL-PROJECT-999",
                          "apk_url": "https://cdn.example.com/x.apk"},
                    headers=headers, timeout=30)
    print(f"\n--- 匹配不到: HTTP {r3.status_code} {r3.text[:300]}")

    # 4) AD 冲突 → 应告警管理员群、不发客户群
    r4 = httpx.post(f"{base}/api/v1/notify/project",
                    json={"project_id": sample.project_id,
                          "apk_url": "https://cdn.example.com/x.apk",
                          "ad_info": "definitely_wrong_ad"},
                    headers=headers, timeout=30)
    print(f"\n--- AD 冲突: HTTP {r4.status_code} {r4.text[:400]}")

    print("\n[selftest] 完成")
    if r.status_code == 200 and b2.get("deduped") is True:
        print("[OK] 正常通知与去重均符合预期")
    else:
        print("[WARN] 有不符合预期的结果，看上面的输出")


if __name__ == "__main__":
    raise SystemExit(main())
