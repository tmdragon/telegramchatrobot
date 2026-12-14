"""应用入口（Phase 1 + Phase 2）。

加载配置 → 初始化 SQLite → 拉一次所有 sheet → 打印摘要 → 启动 FastAPI UI。
Phase 3+ 在此基础上加 Bot / Scheduler。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import uvicorn

from src.config import load_config
from src.sheets.auth import make_gspread_client
from src.sheets.repo import SheetRepo
from src.sheets.mapping_repo import MappingRepo
from src.store.db import Store


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="checkGPRobot")
    parser.add_argument("--secrets", type=Path,
                        default=Path("config/secrets.yaml"))
    parser.add_argument("--sheets", type=Path,
                        default=Path("config/sheets.yaml"))
    parser.add_argument("--scheduler-config", type=Path,
                        default=Path("config/scheduler.yaml"),
                        help="scheduler.yaml 路径;生产部署指向 /etc/checkgprobot/scheduler.yaml")
    parser.add_argument("--db", type=Path,
                        default=Path("data/checkgprobot.db"))
    args = parser.parse_args(argv)

    # Windows 上 stdout/stderr 重定向到文件时用 GBK,打印 '•'/emoji 会
    # UnicodeEncodeError 直接崩在启动阶段。统一切 UTF-8 输出。
    for _stream in (sys.stdout, sys.stderr):
        if hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")

    cfg = load_config(args.secrets, args.sheets)
    print(f"[config] {len(cfg.spreadsheets)} spreadsheets configured")

    args.db.parent.mkdir(parents=True, exist_ok=True)
    store = Store(args.db)
    store.init_schema()
    print(f"[store] SQLite initialized at {args.db}")

    client = make_gspread_client(cfg.google_service_account_json)
    repo = SheetRepo(client)
    from src.web.cache import ProjectCache
    cache = ProjectCache()
    projects = repo.fetch_all(cfg.spreadsheets)
    print(f"[data] Loaded {len(projects)} projects")
    for p in projects:
        status = p.status.value if p.status else "UNKNOWN"
        print(f"  • {p.project_id} {p.project_name or ''} — {status}")

    # 把首次拉到的项目灌进 cache（UI 立即可见，无需等 background refresher）
    cache.replace(projects)
    # 软删除标记以库为准：启动时同步一次，已删除项目不会因为这次拉表重新出现。
    try:
        cache.set_deleted(store.list_deleted_project_ids())
    except Exception as e:  # noqa: BLE001
        print(f"[warn] 读取已删除项目标记失败: {e}")
    # 从 project_state 表恢复 status_changed_at,避免重启后 dwell_seconds 归零。
    # (BackgroundRefresher 也会调,但要等下一个 refresh tick 才生效,期间 UI 显示 0)
    store.hydrate_project_state(projects)

    # 持久化 sheet 快照（Phase 1 简化：把整个 Project 序列化为快照）
    from datetime import datetime, timezone
    fetched_at = datetime.now(timezone.utc)
    for ss in cfg.spreadsheets:
        try:
            sh = client.open_by_key(ss.id)
            ws = sh.worksheet(ss.name)
            rows = ws.get_all_values()
            store.save_sheet_snapshot(
                spreadsheet_id=ss.id,
                sheet_name=ss.name,
                fetched_at=fetched_at,
                rows_json=json.dumps(rows, ensure_ascii=False),
                parse_errors=None,
            )
        except Exception as e:
            print(f"[warn] failed to snapshot {ss.name}: {e}")

    # 加载并打印映射
    mapping_repo = MappingRepo(client)
    try:
        mappings = mapping_repo.load_all()
        for m in mappings:
            store.save_mapping_snapshot(m)
        print(f"[mapping] Loaded {len(mappings)} mappings")
    except Exception as e:
        print(f"[warn] mapping load skipped: {e}")

    # ========== Phase 2 + Phase 3: 启动 FastUI + Bot + Scheduler ==========
    # 把所有 deps 注入到 FastAPI app
    from src.web.app import create_app
    from src.web.refresher import BackgroundRefresher
    from src.bot.service import BotService
    from src.bot.broadcast import BroadcastSvc
    from src.scheduler.config import load_scheduler_config
    from src.scheduler.jobs import build_scheduler

    # Token 是占位符时不构造 BotService（让 lifespan 跳过 bot/scheduler，仅跑 UI）
    token = cfg.telegram_bot_token or ""
    bot_service = BotService() if (token and ":" in token and not token.startswith("REPLACE")) else None

    # gp-packer-server client:env 里有 token 才构造（无 token 时路由层返回 503）
    from src.gp_packer import GpPackerClient
    gp_packer_client = (
        GpPackerClient(base_url=cfg.gp_packer_base_url, token=cfg.gp_packer_token)
        if cfg.gp_packer_token else None
    )
    if gp_packer_client:
        print(f"[gp_packer] client ready → {cfg.gp_packer_base_url}")
    else:
        print("[gp_packer] no token configured; /api/projects/*/refresh-hash returns 503")
    scheduler_cfg_path = args.scheduler_config
    # 缺 scheduler.yaml 时回退默认配置（BroadcastConfig 自带 times/weekdays_only 默认）
    try:
        scheduler_cfg = load_scheduler_config(scheduler_cfg_path)
    except FileNotFoundError:
        from src.scheduler.config import BroadcastConfig
        scheduler_cfg = BroadcastConfig()
    broadcast_svc = BroadcastSvc(
        bot_service=bot_service,
        mapping_repo=mapping_repo,
        store=store,
        cache=cache,
        admin_chat_id=int(cfg.admin_chat_id),
        per_status_thresholds=scheduler_cfg.per_status_thresholds,
        admin_broadcast_chats=scheduler_cfg.admin_broadcast_chats,
        # 状态播报的管理群副本 + 新建订单通知（默认关；scheduler.yaml / 环境变量可开）
        admin_status_copy_enabled=getattr(scheduler_cfg, "admin_status_copy_enabled", False),
    ) if bot_service is not None else None

    # 把 cfg.display_timezone 应用到 templates（播报时间戳按本地时区显示）
    from src.bot import templates as bot_templates
    bot_templates._set_display_tz(cfg.display_timezone)
    # 提前构造 refresher，事件驱动模式下 scheduler 需要它
    refresher = BackgroundRefresher(repo, mapping_repo, store, cfg, cache)
    scheduler = build_scheduler(broadcast_svc, scheduler_cfg, refresher=refresher) if bot_service is not None else None

    # 「已上架通报发出后自动发投放信息」：默认关闭
    # （CHECKGPROBOT_AUTO_PUBLISH_INFO 未设 = 不生效）。
    # 挂在 broadcast_svc 上，由 broadcast_project 在通报发出之后调用（顺序硬要求）。
    if broadcast_svc is not None:
        from src.bot.publish_info import PublishInfoService
        broadcast_svc.publish_info_svc = PublishInfoService(
            bot_service=bot_service,
            gp_packer_client=gp_packer_client,
            sheet_repo=repo,
            cache=cache,
            admin_broadcast_chats=scheduler_cfg.admin_broadcast_chats,
            admin_chat_id=int(cfg.admin_chat_id),
        )

    # 提审自动化 worker（默认关）。开了才注册定时任务；服务器上还要装 Playwright + Chromium。
    # registry 必须和路由共用同一个实例：worker 等回执、路由投递回执。
    from src.review.vps_report import ReportRegistry

    vps_report_registry = ReportRegistry()
    # 构建记录表：worker 与回调接口共用同一个实例（同一个 SQLite 文件）。
    from src.store.review_build import ReviewBuildStore

    review_build_store = ReviewBuildStore(store.db_path)
    review_build_store.init_schema()
    # 「用户点了重试」的请求记录：worker 靠它认领失败任务接着跑（不会自动重试）。
    from src.store.review_retry import ReviewRetryStore

    review_retry_store = ReviewRetryStore(store.db_path)
    review_retry_store.init_schema()
    # VPS 机器表：机器的唯一来源（建任务与 worker 都读它）。
    from src.store.vps_machine import VpsMachineStore

    vps_machine_store = VpsMachineStore(store.db_path)
    vps_machine_store.init_schema()
    # 群指令「测试通过」触发的 AAB 构建记录（与提审任务那条链路分开）。
    from src.store.bot_build import BotBuildStore

    bot_build_store = BotBuildStore(store.db_path)
    bot_build_store.init_schema()

    # 「开始提审」要把项目状态写回表格，失败还要告警管理员群——告警通道挂在 app.state 上，
    # 而 worker 必须在 create_app 之前建好（scheduler 要带着它进去），所以延迟取 app。
    app_ref: dict[str, object] = {}

    async def mark_review_started(project_id: str) -> None:
        app = app_ref.get("app")
        if app is None:
            return
        from src.web.notify_alerts import alert_status_write_failed
        from src.web.status_writer import STATUS_SECOND_REVIEW, set_project_status

        result = await set_project_status(
            app, project_id, value=STATUS_SECOND_REVIEW, actor="review-worker"
        )
        if result.ok:
            return
        print(f"[review-worker] 状态写回失败 project={project_id}: {result.error}")
        try:
            await alert_status_write_failed(
                app,
                project_id=project_id,
                target_status=STATUS_SECOND_REVIEW,
                error=result.error or "unknown error",
                actor="review-worker",
            )
        except Exception as exc:  # noqa: BLE001 —— 告警失败不能连累提审任务
            print(f"[review-worker] 状态写回告警失败 project={project_id}: {exc}")

    review_worker = None
    if cfg.review_worker_enabled:
        from src.review.build import BuildCoordinator
        from src.review.worker import ReviewWorker
        from src.web.review_workflow import ReviewWorkflow

        if not cfg.review_vps_report_secret or not cfg.review_callback_base_url:
            print("[review-worker] 缺 review_vps_report_secret / review_callback_base_url，不启动")
        elif gp_packer_client is None:
            print("[review-worker] gp-packer 没配置，拿不到下载链接，不启动")
        else:
            review_worker = ReviewWorker(
                workflow=ReviewWorkflow(store, cache, machines=vps_machine_store),
                cache=cache,
                gp_packer_client=gp_packer_client,
                callback_base_url=cfg.review_callback_base_url,
                report_secret=cfg.review_vps_report_secret,
                registry=vps_report_registry,
                # 拿不到 AAB 链接时发起一次构建；回调地址复用同一个公网 base。
                builds=BuildCoordinator(
                    store=review_build_store,
                    gp_packer=gp_packer_client,
                    callback_base_url=cfg.review_callback_base_url,
                ),
                retries=review_retry_store,
                machines=vps_machine_store,
                # 领取任务 = 开始提审 → 状态写「复审中」。
                on_start_review=mark_review_started,
            )
            print("[review-worker] 已启用（串行，每 60 秒扫一次）")
    from src.scheduler.jobs import add_review_worker_job

    scheduler = add_review_worker_job(scheduler, review_worker)

    app = create_app(
        cfg=cfg,
        store=store,
        sheet_repo=repo,
        mapping_repo=mapping_repo,
        bot_service=bot_service,
        scheduler=scheduler,
        admin_chat_id=int(cfg.admin_chat_id) if bot_service is not None else None,
        admin_broadcast_chats=(
            scheduler_cfg.admin_broadcast_chats if bot_service is not None else []
        ),
        broadcast_cfg=scheduler_cfg,
    )
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    # 「开始提审」的状态写回要读 app.state（sheet_repo / store / cache）与告警通道。
    app_ref["app"] = app
    # 与 worker 共用同一个回执登记处（create_app 里先建了一个占位实例）。
    app.state.vps_report_registry = vps_report_registry
    # 与 worker 共用同一个构建记录表实例。
    app.state.review_build_store = review_build_store
    # 与 worker 共用同一个重试请求表实例。
    app.state.review_retry_store = review_retry_store
    app.state.vps_machine_store = vps_machine_store
    app.state.review_workflow.machines = vps_machine_store
    app.state.broadcast_svc = broadcast_svc
    app.state.refresher = refresher  # 复用 scheduler 用的同一个实例
    app.state.scheduler_cfg = scheduler_cfg  # 商店监测手动触发用
    app.state.gp_packer_client = gp_packer_client  # 项目 HASH 刷新用,None 表示未配置
    app.state.bot_build_store = bot_build_store  # 群指令触发的 AAB 构建记录
    # 群指令触发的构建：轮询兜底 job（回调是主路径）
    from src.scheduler.bot_build_job import add_bot_build_job

    if add_bot_build_job(
        scheduler, app=app, store=bot_build_store, gp_client=gp_packer_client,
        bot_service=bot_service,
        admin_chat_id=int(cfg.admin_chat_id) if cfg.admin_chat_id else 0,
    ):
        print("[bot-build] 轮询兜底 job 已注册（每 60 秒）")

    print(f"[ui] Listening on http://{cfg.ui_bind}:{cfg.ui_port}")
    print(f"[bot] token={cfg.telegram_bot_token[:6]}... admin={cfg.admin_chat_id}")
    print(f"[scheduler] {len(scheduler_cfg.times)} cron jobs, weekdays_only={scheduler_cfg.weekdays_only}")

    # 单线程 uvicorn（避免 SQLite 并发问题；gspread 已通过 asyncio.to_thread 异步化）
    uvicorn.run(
        app,
        host=cfg.ui_bind,
        port=cfg.ui_port,
        log_level="info",
        access_log=False,
    )
    return 0