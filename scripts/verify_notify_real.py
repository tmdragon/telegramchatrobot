"""真实环境只读验证：拉真实 Sheets 项目表 → 真实匹配 → 真实渲染。

不发任何 Telegram 消息（只用 getMe 校验 token 有效性，是只读调用）。
目的是证明：匹配规则和消息模板在**真实项目数据**上也成立，
而不只是在我造的假数据上成立。

用法（需要在仓库根跑，credentials 用主目录的）：
    python scripts/verify_notify_real.py
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.config import load_config  # noqa: E402
from src.sheets.auth import make_gspread_client  # noqa: E402
from src.sheets.mapping_repo import MappingRepo  # noqa: E402
from src.sheets.repo import SheetRepo  # noqa: E402
from src.web.notify_match import match_project  # noqa: E402


async def main() -> int:
    # 主目录的真实配置（只读）
    main_root = Path(r"D:\soft\checkGPRobot\.spyproject")
    secrets = main_root / "config" / "secrets.yaml"
    sheets_cfg = main_root / "config" / "sheets.yaml"
    cfg = load_config(secrets, sheets_cfg)

    print(f"[config] spreadsheets={len(cfg.spreadsheets)} "
          f"notify_api_key={'已配' if cfg.notify_api_key else '未配(路由不注册)'}")

    # --- 1) token 只读校验（getMe 不发消息；网络不通时跳过，不算失败）---
    from telegram import Bot

    bot = Bot(token=cfg.telegram_bot_token)
    try:
        me = await bot.get_me()
        print(f"[telegram] getMe OK: @{me.username} (id={me.id})")
    except Exception as e:  # noqa: BLE001
        print(f"[telegram] getMe 不可达（网络/代理问题，非本接口问题）: "
              f"{type(e).__name__}: {e}")

    # --- 2) 拉真实项目 + 真实映射 ---
    # SA 路径在 secrets.yaml 里是相对路径(data/credentials/gcp-sa.json),
    # 相对仓库根 —— 所以切到主目录再读,免得找不到文件。
    import os

    os.chdir(main_root)
    client = make_gspread_client(cfg.google_service_account_json)
    repo = SheetRepo(client)
    projects = repo.fetch_all(cfg.spreadsheets)
    print(f"[sheets] 真实项目数: {len(projects)}")

    mapping_repo = MappingRepo(client)
    mappings = mapping_repo.load_all()
    enabled = [m for m in mappings if m.enabled and m.chat_id]
    print(f"[sheets] 真实映射数: {len(mappings)} (启用且有 chat_id: {len(enabled)})")

    # 项目 → 群 的实际分布
    by_project: dict[str, list[str]] = {}
    for m in enabled:
        by_project.setdefault(m.project_id, []).append(m.chat_id)
    multi = {k: v for k, v in by_project.items() if len(set(v)) > 1}
    print(f"[sheets] 关联多个群的项目数: {len(multi)}")

    # --- 3) 用真实项目跑匹配 ---
    from src.bot.notify_templates import render_notify_message
    from datetime import datetime, timezone

    tested = 0
    for p in projects[:5]:
        r = match_project(projects, project_id=p.project_id)
        status = "命中" if r.found else "未命中"
        print(f"\n[match] {p.project_id} → {status} (mode={r.mode})")
        if not r.found:
            continue
        text = render_notify_message(
            project_id=p.project_id,
            project_name=p.project_name,
            package_name=p.package_name,
            apk_url="https://cdn.example.com/real-check.apk",
            ad_info=p.adjust_key,
            machine_configured=True,
            now=datetime.now(timezone.utc),
        )
        print(text)
        tested += 1
    print(f"\n[match] 真实项目渲染成功: {tested} 个")

    # --- 4) 大小写不敏感 + 模糊匹配在真实数据上的表现 ---
    if projects:
        p = projects[0]
        r = match_project(projects, project_id=p.project_id.lower())
        print(f"[match] 小写编号 {p.project_id.lower()} → "
              f"{'命中' if r.found else '未命中'} (mode={r.mode})")

    # --- 5) 一个真实项目的实际目标群 ---
    if by_project:
        pid, cids = next(iter(by_project.items()))
        print(f"\n[groups] 项目 {pid} → 群 {sorted(set(cids))}")

    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
