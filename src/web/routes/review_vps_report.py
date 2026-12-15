"""VPS 结果回传接口（canary / report）。

这两条路由**不走 review session**：调用方是项目 VPS 上的 ``curl.exe``，没有浏览器登录态。
它们靠 :mod:`src.review.vps_report` 的一次性 HMAC 令牌鉴权，因此必须在 nginx 里单独放行
（``auth_basic off``），否则 VPS 的 curl 会被 Basic Auth 挡在门外。

安全约束（每一条都要守住）：

- 令牌只在请求头里读，**不进日志、不进审计、不回显**。
- 任务不存在与令牌无效回**同一个**响应，不泄露任务是否存在。
- 响应体只有 ``{"ok": true}``，不回任何项目数据。
- 令牌单次有效：同一枚令牌第二次出现一律当无效处理。
"""
from __future__ import annotations

import json
import logging
from urllib.parse import parse_qs

from fastapi import APIRouter, HTTPException, Request

from src.models.review import ReviewAudit
from src.review.vps_report import (
    KIND_CANARY,
    KIND_IME_CHECK,
    KIND_IME_REMOVE,
    KIND_REPORT,
    TokenError,
    verify_token,
)

router = APIRouter(prefix="/api/review")
log = logging.getLogger(__name__)

_UNAUTHORIZED = "invalid vps report token"
_MAX_BODY_BYTES = 4096


def _registry(request: Request):
    registry = getattr(request.app.state, "vps_report_registry", None)
    if registry is None:
        raise HTTPException(503, "vps report registry not configured")
    return registry


def _authorize(request: Request, task_id: str, kind: str) -> None:
    """校验令牌并标记已消费。**任何失败都回同一句文案。**"""
    secret = getattr(request.app.state, "vps_report_secret", "") or ""
    token = request.headers.get("x-vps-report-token", "")
    registry = _registry(request)
    try:
        verify_token(secret, task_id, kind, token)
    except TokenError:
        raise HTTPException(401, _UNAUTHORIZED) from None
    if not registry.consume(token):
        raise HTTPException(401, _UNAUTHORIZED)
    store = getattr(request.app.state, "store", None)
    if store is None or store.get_review_task(task_id) is None:
        raise HTTPException(401, _UNAUTHORIZED)


async def _read_fields(request: Request) -> dict[str, str]:
    """VPS 用 ``curl -d`` 发的是表单；也接受 JSON。两种都解析不了就当空。"""
    body = await request.body()
    if not body or len(body) > _MAX_BODY_BYTES:
        return {}
    content_type = (request.headers.get("content-type") or "").lower()
    text = body.decode("utf-8", errors="replace")
    if "application/json" in content_type:
        try:
            data = json.loads(text)
        except ValueError:
            return {}
        if not isinstance(data, dict):
            return {}
        return {str(k): str(v) for k, v in data.items() if v is not None}
    parsed = parse_qs(text, keep_blank_values=False)
    return {key: values[0] for key, values in parsed.items() if values}


def _audit(request: Request, task_id: str, action: str) -> None:
    """回执写审计（只追加）。**不写令牌、不写请求体原文。**"""
    store = getattr(request.app.state, "store", None)
    if store is None:
        return
    from datetime import datetime, timezone
    from uuid import uuid4

    store.append_review_audit(
        ReviewAudit(
            str(uuid4()),
            task_id,
            "vps-callback",
            action,
            datetime.now(timezone.utc),
        )
    )


@router.post("/vps-canary/{task_id}")
async def post_vps_canary(task_id: str, request: Request):
    """输入通道自检：收到就说明敲进去的命令原样到了 VPS。

    **收到与被拒都要记一笔**（只记编号，不记令牌）：worker 靠它把
    「命令根本没到 VPS」和「到了但令牌/任务对不上」分开报。
    """
    try:
        _authorize(request, task_id, KIND_CANARY)
    except HTTPException:
        _note_arrival(request, task_id, KIND_CANARY, accepted=False)
        log.info("review-vps: 收到 canary 回调但被拒（task=%s）", task_id)
        raise
    _note_arrival(request, task_id, KIND_CANARY, accepted=True)
    log.info("review-vps: 收到 canary 回执（task=%s）", task_id)
    _registry(request).deliver(task_id, KIND_CANARY, {"ok": True})
    return {"ok": True}


def _note_arrival(request: Request, task_id: str, kind: str, *, accepted: bool) -> None:
    """到达计数只给诊断用；注册处没接（503）就跳过。"""
    registry = getattr(request.app.state, "vps_report_registry", None)
    if registry is not None:
        registry.note_arrival(task_id, kind, accepted=accepted)


@router.post("/vps-report/{task_id}")
async def post_vps_report(task_id: str, request: Request):
    """下载结果回传：``size`` + ``sha256``，或 ``error``。"""
    try:
        _authorize(request, task_id, KIND_REPORT)
    except HTTPException:
        _note_arrival(request, task_id, KIND_REPORT, accepted=False)
        log.info("review-vps: 收到 report 回调但被拒（task=%s）", task_id)
        raise
    _note_arrival(request, task_id, KIND_REPORT, accepted=True)
    log.info("review-vps: 收到 report 回执（task=%s）", task_id)
    fields = await _read_fields(request)

    error = (fields.get("error") or "").strip()
    if error:
        payload: dict[str, object] = {"error": error[:200]}
    else:
        sha = (fields.get("sha256") or "").strip()
        raw_size = (fields.get("size") or "").strip()
        if not sha or not raw_size.isdigit():
            raise HTTPException(400, "size and sha256 are required")
        payload = {"size": int(raw_size), "sha256": sha}

    _registry(request).deliver(task_id, KIND_REPORT, payload)
    _audit(request, task_id, "vps_report_received")
    return {"ok": True}


def _audit_ime(request: Request, task_id: str, action: str, langs: str, error: str,
               tips: str = "") -> None:
    """输入法回执写审计（只追加）。

    ``after`` 记语言列表、``before`` 记输入法 TIP 列表：以后排查时能看出这台机器当时
    到底装了哪些输入法、动没动过。**不写令牌、不写请求体原文。**
    """
    store = getattr(request.app.state, "store", None)
    if store is None:
        return
    from datetime import datetime, timezone
    from uuid import uuid4

    store.append_review_audit(
        ReviewAudit(
            str(uuid4()),
            task_id,
            "vps-callback",
            action,
            datetime.now(timezone.utc),
            before=tips[:200] or None,
            after=langs[:200] or None,
            error=error[:200] or None,
        )
    )


async def _ime_receipt(request: Request, task_id: str, kind: str, action: str) -> dict[str, str]:
    """鉴权 + 读表单 + 写审计 + 投递回执。两种 kind 共用。"""
    try:
        _authorize(request, task_id, kind)
    except HTTPException:
        _note_arrival(request, task_id, kind, accepted=False)
        log.info("review-vps: 收到 %s 回调但被拒（task=%s）", kind, task_id)
        raise
    _note_arrival(request, task_id, kind, accepted=True)
    log.info("review-vps: 收到 %s 回执（task=%s）", kind, task_id)
    fields = await _read_fields(request)
    error = (fields.get("error") or "").strip()
    langs = (fields.get("langs") or "").strip()
    if error:
        payload: dict[str, str] = {"error": error[:200]}
    elif not langs:
        raise HTTPException(400, "langs is required")
    else:
        payload = {
            "langs": langs[:200],
            "tips": (fields.get("tips") or "").strip()[:200],
        }
        if fields.get("removed"):
            payload["removed"] = "1"
    _registry(request).deliver(task_id, kind, payload)
    _audit_ime(request, task_id, action, langs, error, payload.get("tips", ""))
    return payload


@router.post("/vps-ime-check/{task_id}")
async def post_vps_ime_check(task_id: str, request: Request):
    """输入法前置检查的回执：VPS 上 ``Get-WinUserLanguageList`` 查到的语言列表。"""
    await _ime_receipt(request, task_id, KIND_IME_CHECK, "vps_ime_check_received")
    return {"ok": True}


@router.post("/vps-ime-remove/{task_id}")
async def post_vps_ime_remove(task_id: str, request: Request):
    """移除中文输入法之后的回执：改完再查一遍的语言列表。"""
    await _ime_receipt(request, task_id, KIND_IME_REMOVE, "vps_ime_remove_received")
    return {"ok": True}
