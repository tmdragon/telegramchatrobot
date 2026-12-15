"""APScheduler AsyncIOScheduler 构建 + 广播 job。

build_scheduler：根据 broadcast_cfg.refresh_interval_minutes 切换模式：
- >0：事件驱动（interval 触发 refresh + 状态变化即播）
- =0：旧模式（cron 定时全员 broadcast_all）

无论哪种模式，都会注册：
- 滞留阈值播报：status 超过 N 小时在内部群提醒（按 stuck_status_hours 配置）
- 商店上架监测：SECOND_REVIEW > 24h 后定时访问商店地址，发现上架即更新 sheet
"""
from __future__ import annotations

import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from apscheduler.triggers.interval import IntervalTrigger

from src.bot.broadcast import BroadcastSvc
from src.bot.templates import BroadcastTrigger
from src.scheduler.config import BroadcastConfig
from src.store_checker import check_app_published, fetch_proxy_url
from src.web.cache import ProjectCache
from src.web.refresher import BackgroundRefresher


log = logging.getLogger(__name__)


def _parse_hhmm(s: str) -> tuple[int, int]:
    h, m = s.split(":")
    return int(h), int(m)


def build_scheduler(
    broadcast_svc: BroadcastSvc,
    broadcast_cfg: BroadcastConfig,
    refresher: BackgroundRefresher | None = None,
) -> AsyncIOScheduler:
    """构造并配置 AsyncIOScheduler。"""
    scheduler = AsyncIOScheduler()

    if broadcast_cfg.refresh_interval_minutes > 0:
        if refresher is None:
            raise ValueError(
                "refresh_interval_minutes > 0 requires a BackgroundRefresher"
            )
        scheduler.add_job(
            _refresh_and_broadcast_wrapper,
            trigger=IntervalTrigger(minutes=broadcast_cfg.refresh_interval_minutes),
            args=(refresher, broadcast_svc),
            id="refresh-and-broadcast",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
    else:
        for t in broadcast_cfg.times:
            hour, minute = _parse_hhmm(t)
            trigger = CronTrigger(hour=hour, minute=minute, timezone="UTC")
            scheduler.add_job(
                _broadcast_job_wrapper,
                trigger=trigger,
                args=(broadcast_svc, broadcast_cfg),
                id=f"broadcast-{t}",
                replace_existing=True,
                max_instances=1,
                coalesce=True,
            )

    # === 滞留阈值播报：每 30 分钟扫一次 ===
    if broadcast_cfg.stuck_status_hours:
        scheduler.add_job(
            _stuck_status_broadcast_wrapper,
            trigger=IntervalTrigger(minutes=30),
            args=(broadcast_svc, broadcast_cfg, refresher.cache if refresher else None),
            id="stuck-status-broadcast",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

    # === 播报对账（只读、只记日志）：找出「状态变了但没有成功播报」的项目 ===
    if refresher is not None:
        scheduler.add_job(
            _broadcast_reconcile_wrapper,
            trigger=IntervalTrigger(minutes=60),
            args=(broadcast_svc,),
            id="broadcast-reconcile",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

    # === 商店上架监测：每 N 分钟扫一次 SECOND_REVIEW 项目 ===
    if broadcast_cfg.store_monitor_interval_minutes > 0 and refresher is not None:
        scheduler.add_job(
            _store_monitor_wrapper,
            trigger=IntervalTrigger(minutes=broadcast_cfg.store_monitor_interval_minutes),
            args=(refresher, broadcast_svc, broadcast_cfg),
            id="store-monitor",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

    # === 在架监控：每 N 小时扫一次已发布项目 ===
    if (
        broadcast_cfg.online_check_interval_hours > 0
        and refresher is not None
    ):
        scheduler.add_job(
            _online_check_wrapper,
            trigger=IntervalTrigger(hours=broadcast_cfg.online_check_interval_hours),
            args=(refresher, broadcast_svc, broadcast_cfg),
            id="online-check",
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )

    return scheduler


# === 提审自动化 worker ===
# 串行：max_instances=1 保证同一时刻只有一个任务在跑（worker 内部还有一把锁双保险）。
REVIEW_WORKER_INTERVAL_SECONDS = 60


def add_review_worker_job(scheduler, review_worker):
    """把提审 worker 挂到 scheduler 上；scheduler 为 None（没起 bot）时新建一个。

    返回要交给 ``create_app`` 的 scheduler——lifespan 只负责启动/关闭一个。
    """
    if review_worker is None:
        return scheduler
    if scheduler is None:
        scheduler = AsyncIOScheduler()
    scheduler.add_job(
        _review_worker_wrapper,
        trigger=IntervalTrigger(seconds=REVIEW_WORKER_INTERVAL_SECONDS),
        args=(review_worker,),
        id="review-worker",
        replace_existing=True,
        max_instances=1,
        coalesce=True,
    )
    return scheduler


async def _review_worker_wrapper(review_worker) -> None:
    """定时入口：跑一个任务。异常不能冒到 scheduler，否则 job 会被摘掉。"""
    try:
        await review_worker.run_once()
    except Exception:  # noqa: BLE001
        log.exception("review-worker: run_once 崩了")


async def _broadcast_reconcile_wrapper(broadcast_svc: "BroadcastSvc") -> None:
    """定时入口：只读对账 —— 找出「状态变了但没有成功播报」的项目并记日志。

    **只读、不发任何消息**：只把欠账写进日志，方便人工补发。
    """
    try:
        rows = await asyncio.to_thread(broadcast_svc.store.find_unbroadcast_projects)
    except Exception:  # noqa: BLE001
        log.exception("broadcast-reconcile: 查询失败")
        return
    if rows:
        log.warning(
            "broadcast-reconcile: %d 个项目状态已变但没有成功播报：%s",
            len(rows),
            "、".join(f"{r['project_id']}({r['status_code']})" for r in rows[:30]),
        )
    else:
        log.info("broadcast-reconcile: 没有欠账")


async def _online_check_wrapper(
    refresher: "BackgroundRefresher",
    broadcast_svc: "BroadcastSvc",
    broadcast_cfg: "BroadcastConfig",
) -> None:
    """定时入口:遍历已发布项目检查在架状态。"""
    await check_online_status(broadcast_svc, broadcast_cfg, refresher)


async def _refresh_and_broadcast_wrapper(
    refresher: BackgroundRefresher,
    broadcast_svc: BroadcastSvc,
) -> None:
    """定时 refresh sheet → 检测变化 → 立即播报每个变化的项目。

    走 refresher 的待播队列：发送失败的变化会留在队列里，下一轮重试，
    不会因为「检测到了但没发出去」就彻底丢掉。
    """
    await refresher.refresh_now()
    await broadcast_svc.broadcast_pending_changes(refresher)


async def _broadcast_job_wrapper(
    broadcast_svc: BroadcastSvc, broadcast_cfg: BroadcastConfig
) -> None:
    """cron 模式入口：工作日过滤 → 全员 broadcast_all。"""
    if broadcast_cfg.weekdays_only:
        if datetime.now(timezone.utc).weekday() >= 5:
            return
    await broadcast_svc.broadcast_all(
        skip_if_no_change=broadcast_cfg.skip_if_no_change,
        dryrun=False,
    )


async def trigger_store_check_now(
    refresher: BackgroundRefresher,
    broadcast_svc: BroadcastSvc,
    broadcast_cfg: BroadcastConfig,
    project_id: str,
) -> dict:
    """手动触发单个项目的商店检查（忽略时间间隔）。"""
    cache = refresher.cache
    if cache is None:
        return {"ok": False, "reason": "no_cache"}
    proj = cache.get(project_id)
    if proj is None:
        return {"ok": False, "reason": "not_found"}
    if not proj.store_url:
        return {"ok": False, "reason": "no_store_url"}
    result = await check_app_published(
        proj.store_url, proj.platform, proxy=broadcast_cfg.store_monitor_proxy_url or None,
    )
    now = datetime.now(timezone.utc)
    proj.last_store_check_at = now
    reason = result.get("reason") or ""
    if result["published"]:
        proj.last_store_check_result = "published"
    elif reason.startswith("error"):
        # URL 错、解析失败等 → UI 显示 reason 而不是误导的 "pending"
        proj.last_store_check_result = reason
    else:
        proj.last_store_check_result = "pending"

    if result["published"]:
        # 上架了！与定时任务同步：写 sheet + refresh + 提醒
        try:
            row = refresher._find_project_row(project_id)
            if row is None:
                await broadcast_svc.broadcast_internal_only_with_text(
                    f"⚠ 商店上架监测: 找不到 {project_id} 在 sheet 中的行"
                )
                return {
                    "ok": True, "published": True, "title": result.get("title"),
                    "reason": result.get("reason"), "sheet_updated": False,
                }
            await asyncio.to_thread(
                refresher.sheet_repo.update_cell_by_header,
                spreadsheet_id=refresher.cfg.spreadsheets[0].id,
                worksheet_name=refresher.cfg.spreadsheets[0].name,
                row=row,
                header_name="状态",
                new_value="已上架",
            )
            await refresher.refresh_now()
            # 关键：proj 是 refresh_now 之前的旧引用，refresh 后 cache 已是新对象，
            # 必须重新 cache.get(project_id) 拿新的（status=PUBLISHED, status_raw='已上架'），
            # 否则 broadcast 会发"复审中"而非"已上架"——用户投诉的根因。
            refreshed = cache.get(project_id)
            if refreshed is not None:
                # 系统检测到上架:记录发布时间(给管理界面展示"何时上架")
                if refreshed.status and refreshed.status.value == "PUBLISHED":
                    refreshed.published_at = now
                try:
                    await broadcast_svc.broadcast_project_now(
                        refresher, refreshed, trigger=BroadcastTrigger.STATUS_CHANGE,
                    )
                except Exception:  # noqa: BLE001
                    log.exception(
                        "store_monitor: broadcast to customer groups failed for %s after publish "
                        "(sheet was updated, manual re-broadcast may be needed)",
                        project_id,
                    )
                proj = refreshed  # 后面引用 project_name/status 时也用新值
            # 这次 refresh 顺带发现的其他项目的状态变化也播出去
            # （它们本来会被这次 refresh 消费掉，再不播就永远丢了）
            await broadcast_svc.broadcast_pending_changes(refresher)
            await broadcast_svc.broadcast_internal_only_with_text(
                f"✅ 商店上架监测: {project_id} ({proj.project_name or '（未命名）'}) "
                f"已从 {proj.status.value if proj.status else '?'} → PUBLISHED。"
                f"检测到：{result.get('title') or '?'}"
            )
            return {
                "ok": True, "published": True, "title": result.get("title"),
                "reason": result.get("reason"), "sheet_updated": True,
            }
        except Exception as e:
            await broadcast_svc.broadcast_internal_only_with_text(
                f"⚠ 商店上架监测更新失败 {project_id}: {e}"
            )
            proj.last_store_check_result = "error"
            return {
                "ok": False, "published": True, "title": result.get("title"),
                "reason": f"update_failed: {e}",
            }
    else:
        next_at = now + timedelta(seconds=broadcast_cfg.store_monitor_min_hours * 3600)
        proj.next_store_check_at = next_at
        refresher.store_check_schedule[project_id] = next_at
        if reason:
            log.info("store_monitor: %s not yet published: %s", project_id, reason)
        return {
            "ok": True, "published": False, "title": result.get("title"),
            "reason": result.get("reason"),
        }


async def _stuck_status_broadcast_wrapper(
    broadcast_svc: BroadcastSvc,
    broadcast_cfg: BroadcastConfig,
    cache: ProjectCache | None,
) -> None:
    """滞留阈值播报：超过 stuck_status_hours 设定的小时数 → 在内部群提醒。

    - CLIENT_REVIEW：内部群 + 项目映射群都发
    - 其他状态（MAKING / WAITING_SUBMIT 等）：只发内部群
    """
    if cache is None:
        return
    now = datetime.now(timezone.utc)
    for project in cache.list_projects():
        if project.status is None or project.status_changed_at is None:
            continue
        st_val = project.status.value
        threshold_hours = broadcast_cfg.stuck_status_hours.get(st_val)
        if not threshold_hours or threshold_hours <= 0:
            continue
        dwell = (now - project.status_changed_at).total_seconds() / 3600
        if dwell < threshold_hours:
            continue
        # CLIENT_REVIEW 发到内部群 + 项目群；其他只发内部群
        if project.status.value == "CLIENT_REVIEW":
            try:
                await broadcast_svc.broadcast_project(project)
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                await broadcast_svc.broadcast_internal_only(project)
            except Exception:  # noqa: BLE001
                pass


async def _store_monitor_wrapper(
    refresher: BackgroundRefresher,
    broadcast_svc: BroadcastSvc,
    broadcast_cfg: BroadcastConfig,
) -> None:
    """商店上架监测：SECOND_REVIEW 状态的项目，定时访问 store_url 判断是否已上架。

    - 每 N 分钟扫一次
    - 距上次检查 ≥ min_hours 才查（避免轰炸）
    - 未上架则下次随机 min~max 小时后查
    - 已上架 → 调 SheetRepo.update_cell 改 sheet 状态为 "已上架" → 触发下次 refresh → 自动播报
    - 检查结果写入 Project.next_store_check_at / last_store_check_at / last_store_check_result（UI 显示）
    """
    cache = refresher.cache
    if cache is None:
        return

    now = datetime.now(timezone.utc)
    min_seconds = broadcast_cfg.store_monitor_min_hours * 3600
    max_seconds = broadcast_cfg.store_monitor_max_hours * 3600

    for project in cache.list_projects():
        if project.status is None or project.status.value != "SECOND_REVIEW":
            continue
        if not project.store_url:
            continue
        # 距下次计划时间：now < next_check_at 则跳过
        scheduled = refresher.store_check_schedule.get(project.project_id)
        if scheduled is not None and now < scheduled:
            project.next_store_check_at = scheduled
            continue
        # 实际检查
        result = await check_app_published(
            project.store_url, project.platform,
            proxy=broadcast_cfg.store_monitor_proxy_url or None,
        )
        # 写入 Project 字段（UI 会读到）
        project.last_store_check_at = now
        reason = result.get("reason") or ""
        if result["published"]:
            project.last_store_check_result = "published"
        elif reason.startswith("error"):
            # URL 错、解析失败等 → UI 显示 reason 而不是误导的 "pending"
            project.last_store_check_result = reason
        else:
            project.last_store_check_result = "pending"
        if not result["published"] and reason:
            log.info("store_monitor: %s not yet published: %s", project.project_id, reason)
        if result["published"]:
            try:
                row = refresher._find_project_row(project.project_id)
                if row is None:
                    await broadcast_svc.broadcast_internal_only_with_text(
                        f"⚠ 商店上架监测: 找不到 {project.project_id} 在 sheet 中的行"
                    )
                    continue
                await asyncio.to_thread(
                    refresher.sheet_repo.update_cell_by_header,
                    spreadsheet_id=refresher.cfg.spreadsheets[0].id,
                    worksheet_name=refresher.cfg.spreadsheets[0].name,
                    row=row,
                    header_name="状态",
                    new_value="已上架",
                )
                # 触发 refresh 让 cache 立即同步
                await refresher.refresh_now()
                # 通知客户群：仅发内部群会让客户群停留在旧状态（复审中），
                # 用户在 Telegram 里永远看不到"已上架"变更通知。
                # 用 refresh 后的最新 project（status_raw="已上架"）发客户群。
                refreshed = cache.get(project.project_id)
                if refreshed is not None:
                    # 系统检测到上架:记录发布时间(给管理界面展示"何时上架")
                    if refreshed.status and refreshed.status.value == "PUBLISHED":
                        refreshed.published_at = now
                    try:
                        await broadcast_svc.broadcast_project_now(
                            refresher, refreshed, trigger=BroadcastTrigger.STATUS_CHANGE,
                        )
                    except Exception:  # noqa: BLE001
                        log.exception(
                            "store_monitor: broadcast to customer groups failed for %s after publish "
                            "(sheet was updated, manual re-broadcast may be needed)",
                            project.project_id,
                        )
                # 这次 refresh 顺带发现的其他项目的状态变化也播出去
                await broadcast_svc.broadcast_pending_changes(refresher)
                await broadcast_svc.broadcast_internal_only_with_text(
                    f"✅ 商店上架监测: {project.project_id} ({project.project_name or '（未命名）'}) "
                    f"已从 SECOND_REVIEW → PUBLISHED。检测到：{result.get('title') or '?'}"
                )
            except Exception as e:  # noqa: BLE001
                await broadcast_svc.broadcast_internal_only_with_text(
                    f"⚠ 商店上架监测更新失败 {project.project_id}: {e}"
                )
                project.last_store_check_result = "error"
        else:
            # 未上架：随机 4-8h 后下次查
            wait_seconds = random.uniform(min_seconds, max_seconds)
            next_at = now + timedelta(seconds=wait_seconds)
            project.next_store_check_at = next_at
            refresher.store_check_schedule[project.project_id] = next_at


async def _online_check_one(
    project,
    broadcast_svc: "BroadcastSvc",
    broadcast_cfg: "BroadcastConfig",
    refresher: "BackgroundRefresher",
) -> dict:
    """单个项目的在架监控检查。返回 {ok, result, reason}。

    流程:
    1. 根据 project.check_mode 决定代理来源
       - 'proxy':从 online_check_proxy_api_url 拉代理(可选 country)
       - 'direct':不走代理
    2. 调 check_app_published(store_url, platform, proxy=...)
    3. published=True → 标记 online,清掉 pending 状态
    4. published=False:
       - 若还没在 pending,设 pending_since=now,attempts=1
       - 否则 attempts += 1
       - 若 attempts >= max_attempts → 标记 offline_confirmed + 改状态为 OFF_SHELF + 广播
    """
    from src.models.status import StatusCode

    url = project.store_url
    if not url:
        return {"ok": False, "result": "no_url", "reason": "store_url is empty"}

    # 决定代理
    proxy = None
    if project.check_mode == "proxy" and broadcast_cfg.online_check_proxy_api_url:
        country = project.proxy_country or broadcast_cfg.online_check_default_country or None
        proxy = await fetch_proxy_url(
            broadcast_cfg.online_check_proxy_api_url, country=country
        )

    result = await check_app_published(url, project.platform, proxy=proxy)
    now = datetime.now(timezone.utc)
    project.last_online_check_at = now

    if result.get("published"):
        # 在线:清掉 pending 状态,正常 PUBLISHED
        project.last_online_check_result = "online"
        project.offline_pending_since = None
        project.offline_pending_attempts = 0
        return {"ok": True, "result": "online", "reason": result.get("reason")}

    # published=False → 进入/累加 pending
    if project.offline_pending_since is None:
        project.offline_pending_since = now
        project.offline_pending_attempts = 1
    else:
        project.offline_pending_attempts += 1

    project.last_online_check_result = "offline_pending"

    max_attempts = broadcast_cfg.online_check_max_attempts
    if project.offline_pending_attempts >= max_attempts:
        # 确认下架 → 改状态 + 广播
        project.last_online_check_result = "offline_confirmed"
        project.offline_pending_since = None
        project.offline_pending_attempts = 0
        # 改状态为 OFF_SHELF
        project.status = StatusCode.OFF_SHELF
        project.status_changed_at = now
        # 触发广播(走完整流程:同步 sheet + refresh + 发客户群)
        try:
            row = refresher._find_project_row(project.project_id)
            if row is not None:
                await asyncio.to_thread(
                    refresher.sheet_repo.update_cell_by_header,
                    spreadsheet_id=refresher.cfg.spreadsheets[0].id,
                    worksheet_name=refresher.cfg.spreadsheets[0].name,
                    row=row,
                    header_name="状态",
                    new_value="已下架",
                )
                await refresher.refresh_now()
                refreshed = refresher.cache.get(project.project_id)
                if refreshed is not None:
                    # 2026-12-09 之前这里播报抛异常会被 `except Exception: pass` 吞掉，
                    # 而 broadcast_project_now 当时已经先 ack 出队 → 变更永久丢失、
                    # 无日志无告警。现在 broadcast_project_now 成功才出队，失败会
                    # 留在队列里等下一轮；这里只补一条日志。
                    result_bc = await broadcast_svc.broadcast_project_now(
                        refresher, refreshed, trigger=BroadcastTrigger.STATUS_CHANGE,
                    )
                    if not result_bc.get("sent"):
                        log.warning(
                            "online_check: %s 确认下架后播报未成功（%s），已留在待播队列",
                            project.project_id, result_bc,
                        )
                # 这次 refresh 顺带发现的其他项目的状态变化也播出去
                await broadcast_svc.broadcast_pending_changes(refresher)
            await broadcast_svc.broadcast_internal_only_with_text(
                f"⚠ 在架监控确认下架: {project.project_id} "
                f"({project.project_name or '（未命名）'}) 经过 {max_attempts} 次确认,状态变更为已下架。"
            )
        except Exception as e:  # noqa: BLE001
            await broadcast_svc.broadcast_internal_only_with_text(
                f"⚠ 在架监控变更状态失败 {project.project_id}: {e}"
            )
        return {"ok": True, "result": "offline_confirmed", "reason": result.get("reason")}

    # 还没达到 max_attempts,下次重试
    retry_at = now + timedelta(minutes=broadcast_cfg.online_check_retry_interval_minutes)
    refresher.online_check_schedule[project.project_id] = retry_at
    return {"ok": True, "result": "offline_pending",
            "reason": result.get("reason"),
            "attempts": project.offline_pending_attempts}


async def check_online_status(
    broadcast_svc: "BroadcastSvc",
    broadcast_cfg: "BroadcastConfig",
    refresher: "BackgroundRefresher",
) -> dict:
    """遍历所有 PUBLISHED 项目,逐一检查在架状态。

    Returns:
        {checked, online, offline_pending, offline_confirmed, errors}
    """
    cache = refresher.cache
    if cache is None:
        return {"checked": 0}
    checked = 0
    online = 0
    pending = 0
    confirmed = 0
    errors = 0
    for proj in cache.list_projects():
        if proj.status is None or proj.status.value != "PUBLISHED":
            continue
        checked += 1
        try:
            r = await _online_check_one(proj, broadcast_svc, broadcast_cfg, refresher)
            result = r.get("result")
            if result == "online":
                online += 1
            elif result == "offline_pending":
                pending += 1
            elif result == "offline_confirmed":
                confirmed += 1
            else:
                errors += 1
        except Exception:  # noqa: BLE001
            errors += 1
    return {"checked": checked, "online": online, "offline_pending": pending,
            "offline_confirmed": confirmed, "errors": errors}
