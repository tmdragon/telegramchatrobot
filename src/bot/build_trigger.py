"""群指令「测试通过」→ 向 gp-packer 发起一次 AAB 构建。

接口（对方文档《打包构建接口.md》§ POST /api/v1/builds）::

    POST {base}/api/v1/builds
    Authorization: Bearer <token>
    {"appid": "...", "build_type": "aab", "callback_url": "https://.../?token=..."}

- 201 → 记 build_id；对方在终态时 POST 一次 callback_url（5 秒超时、2xx 即确认）。
- **409** → 同一个 appid 已有构建在跑：**领养它，绝不重发**（回调是别人配的，
  不会打给我们 → 之后只能靠轮询）。
- 其它失败（401/403/410/429/网络）→ **不自动重试**：告警管理群 + 结构化日志里
  **完整记下对方返回的 detail**（2026-12-08 DUND-0002 的 403 就是因为 detail 被
  丢掉才查不清）。调用方据此决定「不写状态」。

幂等与重发（用户 2026-12-09 口径）：

- 构建键 = ``bot:<project_id>:<进入「对方验收中」的时间>``；同一次验收里已经成功
  发起过 → 复用记录，**绝不重发**。
- 上次**请求当场失败**（``request_failed``）→ 状态没动，用户处理完可以重发指令：
  每次重发是一条新记录（键带 ``~2`` / ``~3`` … 后缀）。重发前先看对方那边有没有
  该 appid **在跑**的构建，有就领养、不重发（兜住「请求其实发出去了」的情况）。
- 记录**先落库再发请求**：POST 之后崩溃时，轮询 job 会靠这条 ``status=requested``
  的记录去对方构建列表里领养，既不漏结果也不重复发（见 build_result._adopt_running）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from src.gp_packer_builds import BUILD_TERMINAL_STATUSES, build_status
from src.gp_packer_errors import (
    GpPackerAuthError,
    GpPackerConflict,
    GpPackerError,
    GpPackerRateLimited,
)
from src.review.build_callback import build_callback_url, mint_callback_token
from src.store.bot_build import BotBuild, BotBuildStore

log = logging.getLogger(__name__)

BUILD_TYPE = "aab"


def make_build_key(project_id: str, changed_at: datetime, attempt: int = 1) -> str:
    """构建键（幂等键）：同一次状态变更只发一次构建。

    ``attempt`` > 1 表示「上次请求当场失败、用户重发指令」的第 N 次尝试；后缀用 ``~``
    （URL 路径安全字符，``#`` 会变成片段、``?`` 会变成查询串，都不能用于回调地址）。
    """
    base = f"bot:{project_id}:{changed_at.isoformat()}"
    return base if attempt <= 1 else f"{base}~{attempt}"


async def trigger_build(
    *,
    gp_client,
    store: BotBuildStore,
    callback_base: str,
    project_id: str,
    appid: str,
    changed_at: datetime,
    alert_admin=None,
) -> dict:
    """发起（或复用）一次 AAB 构建。

    Returns: ``{"ok": bool, "build_key": str, "build_id": int|None, "adopted": bool,
               "status": str, "error": str, "reused": bool, "attempt": int}``。
    **任何失败都不抛**，由调用方决定怎么回执（口径：失败就不写状态）。
    """
    base_key = make_build_key(project_id, changed_at)
    prior = [
        r for r in store.list_for_project(project_id)
        if r.build_key == base_key or r.build_key.startswith(base_key + "~")
    ]
    attempt = len(prior) + 1

    if prior:
        last = prior[-1]
        if last.status == "request_failed":
            # 上次请求当场失败 → 允许这次人工重发（走下面的新尝试）。
            log.info("bot-build: %s 上次请求失败（%s），本次重发 attempt=%s",
                     last.build_key, last.error, attempt)
        elif last.result_received:
            # 本次验收的构建已经跑完了（成功/失败都已消费）→ 不再重复发起。
            # 客户群回执会写「已通知管理员」，所以这里**必须真的告警**（F4）。
            log.warning("bot-build: %s 构建已结束（status=%s），不重复发起",
                        last.build_key, last.status)
            if alert_admin is not None:
                await alert_admin(
                    f"⚠ {project_id} 本次验收的构建已结束（status={last.status}），"
                    "指令没有重复发起构建，请人工核对项目状态"
                )
            return {"ok": False, "build_key": last.build_key, "build_id": last.build_id,
                    "adopted": last.adopted, "status": last.status, "reused": True,
                    "attempt": attempt,
                    "error": f"本次验收的构建已结束（{last.status}），不重复发起"}
        else:
            # 还在跑（或已发起未拿到结果）→ 复用，绝不重发。
            log.info("bot-build: %s 已有构建记录（build_id=%s status=%s），不重复发起",
                     last.build_key, last.build_id, last.status)
            return {"ok": True, "build_key": last.build_key, "build_id": last.build_id,
                    "adopted": last.adopted, "status": last.status, "error": "",
                    "reused": True, "attempt": attempt}

    build_key = make_build_key(project_id, changed_at, attempt)
    token, token_hash = mint_callback_token()
    row = BotBuild(build_key=build_key, project_id=project_id, appid=appid,
                   callback_token_hash=token_hash, requested_at=datetime.now(timezone.utc),
                   status="requested")
    try:
        callback_url = build_callback_url(callback_base, build_key, token)
    except ValueError as exc:
        return await _fail(store, row, f"回调地址不合规：{exc}", alert_admin, attempt)

    # 重发之前先看对方那边有没有该 appid **在跑**的构建：有就领养，不重发
    # （上次可能是「请求发出去了但我们判成失败」，例如网络超时）。
    if attempt > 1:
        running = await _adopt(gp_client, appid, only_running=True)
        if running is not None:
            _fill_from_payload(row, running)
            row.adopted = True
            store.save(row)
            log.warning("bot-build: %s 重发前发现对方已有在跑的构建，领养 build_id=%s",
                        build_key, row.build_id)
            return {"ok": True, "build_key": build_key, "build_id": row.build_id,
                    "adopted": True, "status": row.status, "error": "", "reused": False,
                    "attempt": attempt}

    # **先落记录再发请求**（见模块 docstring）。
    store.save(row)

    try:
        created = await gp_client.create_build(
            appid, build_type=BUILD_TYPE, callback_url=callback_url,
        )
    except GpPackerConflict:
        # 409 = 对方说这个 appid 有构建在跑 → 只认**非终态**的那条（口径与
        # build_result._adopt_running 一致；终态老构建不能顶数）。
        adopted = await _adopt(gp_client, appid, only_running=True)
        if adopted is None:
            return await _fail(store, row, "409 之后在构建列表里找不到该 appid 还在跑的构建",
                               alert_admin, attempt)
        _fill_from_payload(row, adopted)
        row.adopted = True
        store.save(row)
        log.warning("bot-build: %s 对方已有构建在跑（409），领养 build_id=%s",
                    build_key, row.build_id)
        return {"ok": True, "build_key": build_key, "build_id": row.build_id,
                "adopted": True, "status": row.status, "error": "", "reused": False,
                "attempt": attempt}
    except (GpPackerAuthError, GpPackerRateLimited, GpPackerError) as exc:
        detail = getattr(exc, "detail", None) or ""
        status_code = getattr(exc, "status", None)
        message = f"HTTP {status_code}：{detail or exc}"
        return await _fail(store, row, message, alert_admin, attempt)

    _fill_from_payload(row, created)
    store.save(row)
    log.info("bot-build: %s 已发起 AAB 构建（build_id=%s status=%s）",
             build_key, row.build_id, row.status)
    return {"ok": True, "build_key": build_key, "build_id": row.build_id,
            "adopted": False, "status": row.status, "error": "", "reused": False,
            "attempt": attempt}


def _fill_from_payload(row: BotBuild, payload: dict) -> None:
    row.build_id = _as_int(payload.get("id"))
    row.status = build_status(payload) or "queued"
    row.version_code = _as_int(payload.get("version_code"))
    row.result_received = build_status(payload) in BUILD_TERMINAL_STATUSES


async def _adopt(gp_client, appid: str, *, only_running: bool = False) -> Optional[dict[str, Any]]:
    """从对方构建列表里找该 appid 最新的一条（对方文档：最新在前）。

    ``only_running=True`` 时只认**还没终态**的构建 —— 重发前用它判断「上次请求其实
    发出去了」，终态的老构建不能拿来顶数（否则会把状态误判成本次构建的结果）。
    """
    try:
        builds = await gp_client.list_builds()
    except GpPackerError:
        return None
    candidates = [b for b in builds if str(b.get("appid") or "").lower() == appid.lower()]
    if only_running:
        candidates = [b for b in candidates if build_status(b) not in BUILD_TERMINAL_STATUSES]
    return candidates[0] if candidates else None


async def _fail(store, row: BotBuild, message: str, alert_admin, attempt: int = 1) -> dict:
    """构建请求当场失败：把已落的那条记录标成失败并处置、结构化日志、告警管理群。

    **不自动重试**：状态由调用方保持不变，用户处理完可以重发指令（= 新的一次尝试）。
    """
    row.status = "request_failed"
    row.error = message[:300]
    row.consumed = True
    store.save(row)
    log.error(
        "bot-build: 发起 AAB 构建失败 build_key=%s project=%s appid=%s 对方返回=%s",
        row.build_key, row.project_id, row.appid, message,
    )
    if alert_admin is not None:
        await alert_admin(
            f"⚠ 发起 AAB 构建失败：project={row.project_id} appid={row.appid} {message}"
            "（状态未改动，仍可重发 /测试通过）"
        )
    return {"ok": False, "build_key": row.build_key, "build_id": None, "adopted": False,
            "status": "request_failed", "error": message, "reused": False, "attempt": attempt}


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
