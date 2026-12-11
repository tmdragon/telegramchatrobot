"""FastAPI 应用工厂。

create_app() 接收 Phase 1+2 的 deps + Phase 3 的 bot_service / scheduler，
构造 FastAPI 实例，注册 Jinja2 环境（autoescape=True）、自定义过滤器、
`/health` 路由，并在 app.state 挂上所有依赖供后续路由访问。

Phase 3：增加 lifespan context manager，启动 BotService + Scheduler，
关闭时反向释放。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import asyncio

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles
from starlette.templating import Jinja2Templates

from src.config import AppConfig
from src.sheets.repo import SheetRepo
from src.sheets.mapping_repo import MappingRepo
from src.store.db import Store
from src.store.notify_log import NotifyLog
from src.store.gp_notify_log import GpNotifyLog
from src.web.artifact_links import describe_expiry
from src.web.filters import humanize_duration, payment_badge, status_badge
from src.web.vps_info import describe_access


TEMPLATES_DIR = "src/web/templates"


class NoCacheStaticFiles(StaticFiles):
    """静态资源一律带 `Cache-Control: no-cache, must-revalidate`，并且**不做分段下载**。

    浏览器仍然可以缓存，但每次使用前必须回服务端校验（ETag / Last-Modified 命中就 304，
    不会白下载）。不加这个头时，新增或改名的 JS 模块会被旧缓存挡住：例如内联编辑 import 的
    `vps-access.js` 取不到，整个页面的内联编辑都会失效，只能靠用户手动硬刷新。

    2026-12-09 线上事故：浏览器里有一份**没下完**的 app.css 缓存，文件在部署时被换新，
    浏览器用 `Range` 续传，我们这边只认 Range、不认 `If-Range`，于是回了 206（**新文件**的
    一段），浏览器把它接到旧残片后面 → 样式表损坏 → 整页无样式（日志里 15:12:22 两条 206，
    之后一路 304 复用坏缓存）。所以这里把 Range / If-Range 直接摘掉，一律整份 200。
    """

    async def __call__(self, scope, receive, send):
        # Range 是在 FileResponse.__call__ 里按 scope 现读的，所以必须在入口处摘掉。
        headers = [
            (key, value)
            for key, value in scope.get("headers", [])
            if key.lower() not in (b"range", b"if-range")
        ]
        await super().__call__({**scope, "headers": headers}, receive, send)

    async def get_response(self, path: str, scope):
        response = await super().get_response(path, scope)
        response.headers["Cache-Control"] = "no-cache, must-revalidate"
        response.headers["Accept-Ranges"] = "none"
        return response


def _asset_version() -> str:
    """app.css 的版本串（mtime + 字节数）：文件一变，模板里的 URL 就变。

    浏览器据此换 URL 重新整份下载，不会再拿旧缓存去拼新文件。
    """
    path = Path(TEMPLATES_DIR).parent / "static" / "css" / "app.css"
    try:
        stat = path.stat()
    except OSError:
        return "0"
    return f"{int(stat.st_mtime)}-{stat.st_size}"


def create_app(
    cfg: AppConfig,
    store: Store,
    sheet_repo: SheetRepo,
    mapping_repo: MappingRepo,
    bot_service: Optional[object] = None,
    scheduler: Optional[object] = None,
    admin_chat_id: Optional[int] = None,
    admin_broadcast_chats: Optional[list[str]] = None,
    broadcast_cfg: Optional[object] = None,
    notify_log: Optional[NotifyLog] = None,
) -> FastAPI:
    """构造并返回 FastAPI 应用实例。

    Args:
        bot_service: Phase 3 注入 BotService 实例；为 None 时 lifespan 跳过 bot 启动。
        scheduler: Phase 3 注入 AsyncIOScheduler 实例；为 None 时跳过。
        admin_chat_id: 管理员 Telegram user id（int）；为 None 时 bot 命令 admin gate 全放行。
        admin_broadcast_chats: 内部管理群 chat_id 列表（来自 scheduler.yaml），这些群里 /projects 看全表、/status 可查任意项目。
    """
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # === 启动 ===
        # 默认线程池只有 min(32, cpu+4) 个槽（这台 4 核机器 = 8）。并发打 /api/mappings
        # 这类要等 Google Sheets 的请求时，8 个槽占满后剩下的只能排队
        # （实测 12 并发时后 4 个排到 2.8s）。加大到 16 降低排队概率。
        # SQLite 安全性不变：每个线程都通过 Store._conn() 现开自己的连接，
        # sqlite3.connect 默认带 5 秒 busy timeout，写冲突由 SQLite 文件锁串行化，
        # 线程数变多不改变「每线程独立连接」这个模型。
        loop = asyncio.get_running_loop()
        loop.set_default_executor(
            ThreadPoolExecutor(max_workers=16, thread_name_prefix="cgr-io")
        )

        # 映射缓存：注册两个整表读取、预热一次、起后台周期刷新。
        # 预热失败（Sheets 暂时连不上）只记日志，不影响启动。
        mapping_cache = getattr(app.state, "mapping_cache", None)
        if mapping_cache is not None and mapping_cache.enabled:
            try:
                await mapping_cache.start({
                    "load_all": mapping_repo.load_all,
                    "load_all_grouped": mapping_repo.load_all_grouped,
                })
            except Exception as e:  # noqa: BLE001
                print(f"[warn] 映射缓存启动失败，页面首次打开会回源: {e}")
        if bot_service is not None:
            try:
                # 1) build + validate token（不动事件循环）
                await bot_service.init(cfg.telegram_bot_token)
                # 2) 注册 handlers + 注入 bot_data（在 initialize 之前完成——PTB v20+ 契约）
                from src.bot.commands import register_handlers

                cache = app.state.cache
                app.state.review_workflow.cache = cache
                broadcast_svc = app.state.broadcast_svc
                store_ref = app.state.store
                register_handlers(
                    bot_service._app,
                    admin_chat_id=admin_chat_id or 0,
                    admin_broadcast_chats=list(admin_broadcast_chats or []),
                    cache=cache,
                    broadcast_svc=broadcast_svc,
                    bot_service=bot_service,
                    store=store_ref,
                    review_workflow=app.state.review_workflow,
                )
                bot_service._app.bot_data["mapping_repo"] = mapping_repo
                # 群指令「测试通过」要写表格 + 同步 refresher 快照 + 发起 AAB 构建
                bot_service._app.bot_data["refresher"] = getattr(app.state, "refresher", None)
                bot_service._app.bot_data["sheet_repo"] = getattr(app.state, "sheet_repo", None)
                bot_service._app.bot_data["gp_packer_client"] = getattr(
                    app.state, "gp_packer_client", None)
                bot_service._app.bot_data["bot_build_store"] = getattr(
                    app.state, "bot_build_store", None)
                bot_service._app.bot_data["review_callback_base_url"] = (
                    getattr(cfg, "review_callback_base_url", "") or ""
                )
                # 告警要走 notify_alerts.admin_targets()（管理群优先），需要 app 本身
                bot_service._app.bot_data["app"] = app
                # 3) 启动 polling（handlers 已注册）
                await bot_service.start_polling()
            except Exception as e:  # noqa: BLE001
                # bot 起不来不该拖垮 Web UI：比如别处已有实例在用同一个 bot token
                # （Telegram 抛 Conflict: terminated by other getUpdates request）、
                # token 失效、网络不通。UI 照常开，bot 相关功能不可用。
                print(f"[warn] Telegram bot 启动失败，Web UI 继续运行: {e}")

        if scheduler is not None:
            scheduler.start()

        try:
            yield
        finally:
            # === 关闭 ===
            if mapping_cache is not None:
                try:
                    await mapping_cache.stop()
                except Exception:  # noqa: BLE001
                    pass
            if scheduler is not None:
                try:
                    scheduler.shutdown(wait=False)
                except Exception:  # noqa: BLE001
                    pass
            if bot_service is not None:
                try:
                    await bot_service.stop()
                except Exception:  # noqa: BLE001
                    pass

    app = FastAPI(title="checkGPRobot UI", docs_url=None, redoc_url=None, lifespan=lifespan)

    # 挂依赖到 app.state 供路由访问
    app.state.cfg = cfg
    app.state.store = store
    app.state.sheet_repo = sheet_repo
    app.state.mapping_repo = mapping_repo
    # 映射整表读取的缓存（/mappings、/groups 页面与接口用）。
    # 读永不阻塞：打开页面直接给内存里的那份，旧了就在后台回源。
    # 写映射的路由写完 sheet 后必须 `await refresh_mappings(app)` 立刻回源，
    # 否则会出现「改了不生效」；后台周期刷新兜住「直接改 Google Sheets」那条路。
    # 环境变量 CHECKGPROBOT_MAPPING_CACHE_TTL=0 可整个禁用（退回每次都拉 1.3s）。
    from src.web.mapping_cache import MappingCache
    app.state.mapping_cache = MappingCache()
    app.state.bot_service = bot_service
    app.state.scheduler = scheduler
    app.state.admin_chat_id = admin_chat_id
    # 内部管理群 chat_id 列表(scheduler.yaml 的 admin_broadcast_chats)。
    # 通知接口的异常告警要往管理员群发(匹配不到项目 / AD 冲突时)。
    app.state.admin_broadcast_chats = list(admin_broadcast_chats or [])
    from src.web.cache import ProjectCache
    from src.web.review_workflow import ReviewWorkflow
    app.state.cache = ProjectCache()
    app.state.review_workflow = ReviewWorkflow(store, app.state.cache)
    # 机器表在下面建好后再挂上（start_task 靠它判定项目绑了哪台机器）。
    app.state.broadcast_svc = None  # Phase 3 注入 BroadcastSvc
    app.state.broadcast_cfg = broadcast_cfg  # Phase 3 注入 BroadcastConfig(scheduler.yaml)
    app.state.gp_packer_client = None  # main.py 注入 GpPackerClient;None = 未配置,API 返回 503
    # 对外 KEY 查询接口(/api/v1):只有配了 public_api_key 才注册。
    # 没配 = 整套路由不存在(外部访问 404),避免"忘了配还对外开着"。
    raw_key = getattr(cfg, "public_api_key", "")
    app.state.public_api_key = raw_key.strip() if isinstance(raw_key, str) else ""
    # 通知接口(/api/v1/notify):独立一把 KEY。
    raw_notify_key = getattr(cfg, "notify_api_key", "")
    app.state.notify_api_key = (
        raw_notify_key.strip() if isinstance(raw_notify_key, str) else ""
    )
    app.state.notify_dedup_window_seconds = int(
        getattr(cfg, "notify_dedup_window_seconds", 600) or 600
    )
    if notify_log is None:
        db_path = getattr(store, "db_path", None)
        if db_path is not None:
            try:
                notify_log = NotifyLog(db_path)
            except Exception:
                notify_log = None
    if notify_log is not None:
        try:
            notify_log.init_schema()
        except Exception:
            notify_log = None
    app.state.notify_log = notify_log

    # gp-packer 通知发送记录:创建项目后给对方发通知的结果(成功/失败都记)。
    gp_notify_log = None
    db_path = getattr(store, "db_path", None)
    if db_path is not None:
        try:
            gp_notify_log = GpNotifyLog(db_path)
            gp_notify_log.init_schema()
        except Exception:
            gp_notify_log = None
    app.state.gp_notify_log = gp_notify_log
    app.state.review_api_key = getattr(cfg, "review_api_key", "")
    if not isinstance(app.state.review_api_key, str):
        app.state.review_api_key = ""
    app.state.review_api_key = app.state.review_api_key.strip()

    # VPS 结果回传（提审自动化）：一次性 HMAC 令牌鉴权，不走 review session。
    # 令牌密钥没配 = 回传接口一律 401，worker 也不会发命令（见 src/review/worker.py）。
    from src.review.vps_report import ReportRegistry

    app.state.vps_report_registry = ReportRegistry()
    raw_report_secret = getattr(cfg, "review_vps_report_secret", "")
    app.state.vps_report_secret = (
        raw_report_secret.strip() if isinstance(raw_report_secret, str) else ""
    )

    # gp-packer 构建记录：回调接口靠它校验一次性令牌、落终态结果。
    # 独立成表（src/store/review_build.py），跟 review 主表分开。
    review_build_store = None
    db_path = getattr(store, "db_path", None)
    if db_path is not None:
        try:
            from src.store.review_build import ReviewBuildStore

            review_build_store = ReviewBuildStore(db_path)
            review_build_store.init_schema()
        except Exception:
            review_build_store = None
    app.state.review_build_store = review_build_store

    # 「从失败步骤重试」的请求记录：页面按钮 + 接口写它，worker 读它。
    review_retry_store = None
    if db_path is not None:
        try:
            from src.store.review_retry import ReviewRetryStore

            review_retry_store = ReviewRetryStore(db_path)
            review_retry_store.init_schema()
        except Exception:
            review_retry_store = None
    app.state.review_retry_store = review_retry_store

    # VPS 机器表：机器的唯一来源（来源/对方编号/链接/密码/备注 + 与项目的多对多绑定）。
    vps_machine_store = None
    if db_path is not None:
        try:
            from src.store.vps_machine import VpsMachineStore

            vps_machine_store = VpsMachineStore(db_path)
            vps_machine_store.init_schema()
        except Exception:
            vps_machine_store = None
    app.state.vps_machine_store = vps_machine_store
    app.state.review_workflow.machines = vps_machine_store

    # Jinja2 环境（autoescape 默认 on：.html/.xml/.htm；这里强制 on 更稳）
    templates = Jinja2Templates(directory=TEMPLATES_DIR)
    templates.env.autoescape = True
    templates.env.filters["status_badge"] = status_badge
    templates.env.filters["payment_badge"] = payment_badge
    templates.env.filters["humanize_duration"] = humanize_duration
    # 产物下载链接的有效期徽章：模板里 `url | artifact_expiry` 拿到 {state,text,title}。
    templates.env.filters["artifact_expiry"] = describe_expiry
    # vps_info 分享链接的有效期徽章：`cell | vps_access_status`。
    # 只回状态与文案，不回显单元格内容（链接、key、密码都不进 DOM）。
    templates.env.filters["vps_access_status"] = describe_access
    # 样式表带版本号：app.css 一变，URL 就变（见 _asset_version 的说明）。
    templates.env.globals["asset_version"] = _asset_version()
    app.state.templates = templates

    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse({"status": "ok"})

    # 路由（T3 注册 overview，T5 注册 project detail，T10a 注册 mappings）
    from src.web.routes import pages as pages_routes
    app.include_router(pages_routes.router)
    from src.web.routes import api as api_routes
    app.include_router(api_routes.router)
    from src.web.routes import review as review_routes
    app.include_router(review_routes.router)
    from src.web.routes import review_vps_report as review_vps_report_routes
    app.include_router(review_vps_report_routes.router)
    from src.web.routes import review_build_callback as review_build_callback_routes
    app.include_router(review_build_callback_routes.router)
    from src.web.routes import vps_machines as vps_machines_routes
    app.include_router(vps_machines_routes.router)
    app.include_router(vps_machines_routes.pages)
    from src.web.routes import review_pages as review_pages_routes
    app.include_router(review_pages_routes.router)

    if app.state.public_api_key:
        from src.web.routes import public_api as public_api_routes
        app.include_router(public_api_routes.router)

    # 通知接口:只有配了 notify_api_key 才注册(同 /api/v1 的安全约定)。
    if app.state.notify_api_key:
        from src.web.routes import notify_api as notify_api_routes
        app.include_router(notify_api_routes.router)

    # 静态资源（CSS / JS）—— T7a 完成；带 no-cache，避免旧缓存挡住新增的 JS 模块。
    app.mount("/static", NoCacheStaticFiles(directory="src/web/static"), name="static")

    return app
