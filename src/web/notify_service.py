"""通知接口的业务逻辑：匹配项目 → 渲染消息 → 发到该项目的客户群。

路由层（src/web/routes/notify_api.py）只负责鉴权和 HTTP 语义，
真正的流程在这里，方便单独测试。

异常一律抛 HTTPException，状态码语义见 docs/notify-api.md：
- 400 参数缺失 / 没有任何标识字段
- 404 项目不存在 / 项目没有关联客户群
- 409 匹配到多个项目 / 两个标识指向不同项目
- 502 读映射表失败 / Telegram 发送失败
- 503 bot 未配置 / 项目缓存未就绪
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timezone
from typing import Optional

from fastapi import HTTPException

from src.bot.notify_templates import render_notify_message
from src.web.notify_match import match_project

log = logging.getLogger(__name__)


def dedup_key(payload: dict, project_id: str) -> str:
    """去重键：调用方给了 notify_id 就用它，否则用请求内容指纹。

    指纹 = sha256(project_id | apk_url | ad_info | machine_configured)，
    所以"同样的通知重复投递"能被识别，而内容变了就是新通知。
    """
    if payload.get("notify_id"):
        return payload["notify_id"]
    blob = json.dumps(
        {
            "project_id": project_id,
            "apk_url": payload.get("apk_url"),
            "ad_info": payload.get("ad_info"),
            "machine_configured": payload.get("machine_configured"),
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def target_chat_ids(mappings: list, project_id: str) -> list[str]:
    """取该项目的客户群 chat_id（去重，保持表里顺序）。

    一个项目可以关联多个群（映射表一个项目多行），全部发。
    disabled 的映射跳过。
    """
    out: list[str] = []
    for m in mappings:
        if m.project_id != project_id:
            continue
        if not m.enabled:
            continue
        cid = (m.chat_id or "").strip()
        if cid and cid not in out:
            out.append(cid)
    return out


async def dispatch_notify(app, body) -> dict:
    """执行一次通知。返回 200 响应体。

    Args:
        app: FastAPI 实例（读 app.state 上的 cache / bot_service /
             mapping_repo / notify_log）。
        body: NotifyBody（src/web/routes/notify_api.py 里的 pydantic 模型）。
    """
    bot_service = getattr(app.state, "bot_service", None)
    if bot_service is None:
        raise HTTPException(status_code=503, detail="Telegram bot not configured")

    apk_url = (body.apk_url or "").strip()
    if not apk_url:
        raise HTTPException(status_code=400, detail="apk_url is required")
    if not (body.project_id or body.package_name):
        raise HTTPException(
            status_code=400,
            detail="one of project_id or package_name is required",
        )

    cache = getattr(app.state, "cache", None)
    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache not ready")

    result = match_project(
        cache.list_projects(),
        project_id=body.project_id,
        package_name=body.package_name,
    )
    if result.mode == "conflict":
        raise HTTPException(
            status_code=409,
            detail={
                "message": "project_id and package_name point to different projects",
                "candidates": result.candidates,
            },
        )
    if result.ambiguous:
        raise HTTPException(
            status_code=409,
            detail={"message": "ambiguous project", "candidates": result.candidates},
        )
    if not result.found:
        raise HTTPException(status_code=404, detail="project not found")

    project = result.project
    assert project is not None  # found 为 True 时一定有 project

    mapping_repo = getattr(app.state, "mapping_repo", None)
    if mapping_repo is None:
        raise HTTPException(status_code=503, detail="mapping repo not configured")
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        log.exception("mapping load failed for notify")
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")

    chat_ids = target_chat_ids(mappings, project.project_id)
    if not chat_ids:
        raise HTTPException(
            status_code=404,
            detail=f"no enabled customer group mapped for project {project.project_id}",
        )

    key = dedup_key(body.model_dump(), project.project_id)
    notify_log = getattr(app.state, "notify_log", None)
    window = int(getattr(app.state, "notify_dedup_window_seconds", 600))
    if notify_log is not None:
        dup = await asyncio.to_thread(
            notify_log.is_duplicate, key, window, notify_id=body.notify_id
        )
        if dup:
            return {
                "ok": True,
                "deduped": True,
                "project_id": project.project_id,
                "matched_by": result.mode,
                "chat_ids": chat_ids,
                "sent": 0,
                "failed": 0,
                "detail": "duplicate notification skipped",
            }

    ad_info = (body.ad_info or "").strip() or project.adjust_key
    text = render_notify_message(
        project_id=project.project_id,
        project_name=project.project_name,
        package_name=project.package_name,
        apk_url=apk_url,
        ad_info=ad_info,
        machine_configured=body.machine_configured,
        now=datetime.now(timezone.utc),
        extra_note=body.note,
    )

    sent = 0
    failed = 0
    errors: list[str] = []
    for chat_id in chat_ids:
        chat_ok = False
        chat_error: Optional[str] = None
        try:
            await bot_service.send_message(chat_id, text)
            sent += 1
            chat_ok = True
        except Exception as e:  # noqa: BLE001
            failed += 1
            chat_error = f"{type(e).__name__}: {e}"
            errors.append(f"{chat_id}: {chat_error}")
        if notify_log is not None:
            # 按群记成功/失败：多群时不能用一个累计计数当结论，
            # 否则第一个群失败会把后面成功的群也记成失败。
            await asyncio.to_thread(
                notify_log.record,
                dedup_key=key,
                notify_id=body.notify_id,
                project_id=project.project_id,
                chat_id=chat_id,
                success=chat_ok,
                error=chat_error,
            )

    if failed:
        raise HTTPException(
            status_code=502,
            detail={
                "message": "telegram send failed",
                "sent": sent,
                "failed": failed,
                "errors": errors,
            },
        )

    return {
        "ok": True,
        "deduped": False,
        "project_id": project.project_id,
        "project_name": project.project_name,
        "matched_by": result.mode,
        "chat_ids": chat_ids,
        "sent": sent,
        "failed": failed,
        "message_preview": text,
    }
