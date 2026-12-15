"""gp-packer 构建结果回调接口。

对方在构建进入终态时向 ``callback_url`` 发一次 HTTP POST（``application/json``），
**不转发我们的 Bearer token**、只投递一次、超时 5 秒、任何 2xx 视为确认。所以这条
路由自带鉴权：按任务一次性生成的令牌放在 URL 查询串里，库里只存它的 SHA256 哈希。

安全约束（每一条都要守住）：

- 令牌无效 / 任务没有构建记录 / 已经处理过 / 载荷与记录对不上 —— 回**同一句** 401，
  不泄露任务是否存在、也不泄露令牌是否猜对。
- 令牌只在查询串里读，**不进日志、不进审计、不回显**。
- 响应体只有 ``{"ok": true}``，不回任何项目数据。
- 处理必须快（对方 5 秒超时）：这里只落库，取下载链接由 worker 下一轮做。

nginx 里这条路径要单独放行（``auth_basic off``），跟 ``/api/review/vps-`` 一样。
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request

from src.gp_packer_builds import BUILD_TERMINAL_STATUSES, build_status
from src.models.review import ReviewAudit
from src.review.build_callback import record_build_result, token_matches

router = APIRouter(prefix="/api/review")

_UNAUTHORIZED = "invalid build callback token"
_MAX_BODY_BYTES = 16384


def _store(request: Request):
    store = getattr(request.app.state, "review_build_store", None)
    if store is None:
        raise HTTPException(503, "build callback not configured")
    return store


def _bot_store(request: Request):
    """群指令「测试通过」触发的构建记录（没有提审任务，用 build_key 当 task_id）。"""
    return getattr(request.app.state, "bot_build_store", None)


async def _read_json(request: Request) -> dict:
    body = await request.body()
    if not body or len(body) > _MAX_BODY_BYTES:
        raise HTTPException(400, "invalid build payload")
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        raise HTTPException(400, "invalid build payload") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "invalid build payload")
    return data


def _audit(request: Request, task_id: str, status: str) -> None:
    """只追加审计。**不写令牌、不写请求体原文。**"""
    store = getattr(request.app.state, "store", None)
    if store is None:
        return
    store.append_review_audit(
        ReviewAudit(
            str(uuid4()),
            task_id,
            "gp-packer-callback",
            "build_result_received",
            datetime.now(timezone.utc),
            after=status,
        )
    )


@router.post("/build-callback/{task_id}")
async def post_build_callback(task_id: str, request: Request):
    """记录 gp-packer 的构建终态结果。

    ``task_id`` 既可能是提审任务 id，也可能是群指令触发的构建键（``bot:...``）。
    先按提审任务查，查不到再按构建键查；**两边都查不到 / 令牌不对一律同一句 401**。
    """
    token = request.query_params.get("token", "")
    store = _store(request)
    row = store.get(task_id)
    if row is not None:
        return await _handle_review_build(request, store, task_id, row, token)

    bot_store = _bot_store(request)
    bot_row = bot_store.get(task_id) if bot_store is not None else None
    if bot_row is not None:
        return await _handle_bot_build(request, bot_store, task_id, bot_row, token)

    raise HTTPException(401, _UNAUTHORIZED)


async def _handle_review_build(request: Request, store, task_id: str, row, token: str):
    # 令牌不对、任务没有构建记录 —— 同一句文案，不给枚举机会。
    if not token_matches(row.callback_token_hash, token):
        raise HTTPException(401, _UNAUTHORIZED)
    if row.result_received:
        # 对方只投递一次；重复投递（重放）一律当无效。
        raise HTTPException(401, _UNAUTHORIZED)

    payload = await _read_json(request)
    status = build_status(payload)
    if status not in BUILD_TERMINAL_STATUSES:
        raise HTTPException(400, "unsupported build status")

    recorded = record_build_result(store, task_id, payload)
    if recorded is None:
        # 构建 id / appid 与记录对不上：不泄露细节，按无效处理，交给轮询兜底。
        raise HTTPException(401, _UNAUTHORIZED)

    _audit(request, task_id, status)
    return {"ok": True}


async def _handle_bot_build(request: Request, bot_store, build_key: str, row, token: str):
    """群指令触发的构建：同样只认第一次终态结果，令牌不对/已处理过都回同一句 401。"""
    from src.bot.build_result import apply_result

    if not token_matches(row.callback_token_hash, token):
        raise HTTPException(401, _UNAUTHORIZED)
    if row.result_received:
        raise HTTPException(401, _UNAUTHORIZED)

    payload = await _read_json(request)
    status = build_status(payload)
    if status not in BUILD_TERMINAL_STATUSES:
        raise HTTPException(400, "unsupported build status")
    appid = str(payload.get("appid") or "").strip()
    if appid and appid.lower() != row.appid.lower():
        raise HTTPException(401, _UNAUTHORIZED)
    if row.build_id is not None:
        try:
            if int(payload.get("id")) != int(row.build_id):
                raise HTTPException(401, _UNAUTHORIZED)
        except (TypeError, ValueError):
            raise HTTPException(401, _UNAUTHORIZED) from None

    apply_result(bot_store, row, payload)
    _audit(request, build_key, status)
    return {"ok": True}
