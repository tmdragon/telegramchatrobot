"""群指令「测试通过」→ 向 gp-packer 发起一次 AAB 构建。

接口（对方文档《打包构建接口.md》§ POST /api/v1/builds）::

    POST {base}/api/v1/builds
    Authorization: Bearer <token>
    {"appid": "...", "build_type": "aab", "callback_url": "https://.../...?token=..."}

- 201 → 记 build_id；对方在终态时 POST 一次 callback_url（5 秒超时、2xx 即确认）。
- **409** → 同一个 appid 已有构建在跑：**领养它，绝不重发**（回调是别人配的，
  不会打给我们 → 之后只能靠轮询）。
- 其它失败（401/403/410/429/网络）→ **不重试**：告警管理员群 + 结构化日志里
  **完整记下对方返回的 detail**（2026-12-08 DUND-0002 的 403 就是因为 detail 被
  丢掉才查不清）。状态已经写成「等待AAB包」，这里不改状态。

幂等：同一个 ``build_key``（= ``bot:<project_id>:<状态变更时间>``）已经有记录就不再发。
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
from src.review.build_callback import build_callback_url, hash_token, mint_callback_token
from src.store.bot_build import BotBuild, BotBuildStore

log = logging.getLogger(__name__)

BUILD_TYPE = "aab"


def make_build_key(project_id: str, changed_at: datetime) -> str:
    """幂等键：同一次状态变更只发一次构建。"""
    return f"bot:{project_id}:{changed_at.isoformat()}"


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
               "status": str, "error": str}``。**任何失败都不抛**，由调用方决定怎么回执。
    """
    build_key = make_build_key(project_id, changed_at)
    existing = store.get(build_key)
    if existing is not None:
        log.info("bot-build: %s 已有构建记录（build_id=%s），不重复发起", build_key, existing.build_id)
        return {"ok": True, "build_key": build_key, "build_id": existing.build_id,
                "adopted": existing.adopted, "status": existing.status, "error": "",
                "reused": True}

    token, token_hash = mint_callback_token()
    try:
        callback_url = build_callback_url(callback_base, build_key, token)
    except ValueError as exc:
        return await _fail(store, build_key, project_id, appid, token_hash, changed_at,
                           f"回调地址不合规：{exc}", alert_admin)

    row = BotBuild(build_key=build_key, project_id=project_id, appid=appid,
                   callback_token_hash=token_hash, requested_at=datetime.now(timezone.utc))
    try:
        created = await gp_client.create_build(
            appid, build_type=BUILD_TYPE, callback_url=callback_url,
        )
    except GpPackerConflict:
        adopted = await _adopt(gp_client, appid)
        if adopted is None:
            return await _fail(store, build_key, project_id, appid, token_hash, changed_at,
                               "409 之后在构建列表里找不到该 appid 的构建", alert_admin)
        row.build_id = adopted.get("id")
        row.status = build_status(adopted) or "queued"
        row.version_code = _as_int(adopted.get("version_code"))
        row.adopted = True
        row.result_received = build_status(adopted) in BUILD_TERMINAL_STATUSES
        store.save(row)
        log.warning("bot-build: %s 对方已有构建在跑（409），领养 build_id=%s",
                    build_key, row.build_id)
        return {"ok": True, "build_key": build_key, "build_id": row.build_id,
                "adopted": True, "status": row.status, "error": "", "reused": False}
    except (GpPackerAuthError, GpPackerRateLimited, GpPackerError) as exc:
        detail = getattr(exc, "detail", None) or ""
        status_code = getattr(exc, "status", None)
        message = f"HTTP {status_code}：{detail or exc}"
        return await _fail(store, build_key, project_id, appid, token_hash, changed_at,
                           message, alert_admin)

    row.build_id = _as_int(created.get("id"))
    row.status = build_status(created) or "queued"
    row.version_code = _as_int(created.get("version_code"))
    store.save(row)
    log.info("bot-build: %s 已发起 AAB 构建（build_id=%s status=%s）",
             build_key, row.build_id, row.status)
    return {"ok": True, "build_key": build_key, "build_id": row.build_id,
            "adopted": False, "status": row.status, "error": "", "reused": False}


async def _adopt(gp_client, appid: str) -> Optional[dict[str, Any]]:
    try:
        builds = await gp_client.list_builds()
    except GpPackerError:
        return None
    candidates = [b for b in builds if str(b.get("appid") or "").lower() == appid.lower()]
    return candidates[0] if candidates else None      # 对方文档：最新在前


async def _fail(store, build_key, project_id, appid, token_hash, changed_at,
                message: str, alert_admin) -> dict:
    """构建请求失败：落一条记录（便于排查）、结构化日志、告警管理员群。**不重试。**"""
    store.save(BotBuild(build_key=build_key, project_id=project_id, appid=appid,
                        callback_token_hash=token_hash,
                        requested_at=datetime.now(timezone.utc),
                        status="request_failed", error=message[:300], consumed=True))
    log.error(
        "bot-build: 发起 AAB 构建失败 build_key=%s project=%s appid=%s 对方返回=%s",
        build_key, project_id, appid, message,
    )
    if alert_admin is not None:
        await alert_admin(f"⚠ 发起 AAB 构建失败：project={project_id} appid={appid} {message}")
    return {"ok": False, "build_key": build_key, "build_id": None, "adopted": False,
            "status": "request_failed", "error": message, "reused": False}


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None
