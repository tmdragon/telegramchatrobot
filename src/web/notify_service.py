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
from src.web.notify_alerts import alert_ad_conflict, alert_status_write_failed
from src.web.notify_delivery import deliver
from src.web.notify_resolve import resolve_chat_ids, resolve_project
from src.web.status_writer import STATUS_CLIENT_REVIEW, set_project_status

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
    # 对外契约：项目编号是唯一标识，必填。
    # 包名 / AD 信息不需要对方传 —— 后台按编号查到项目后自己取。
    if not (body.project_id or "").strip():
        raise HTTPException(status_code=400, detail="project_id is required")

    result = await resolve_project(app, body, apk_url)
    project = result.project
    assert project is not None  # found 为 True 时一定有 project

    chat_ids = await resolve_chat_ids(app, project)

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

    # AD 语义：**后台表里的 ADJUST KEY 是唯一权威值**（用户决定 4）。
    # 对方不需要传 ad_info —— 消息里的 AD 一律用后台的值。
    # 这里仍保留冲突拦截：如果调用方（老客户端）多传了 ad_info 且与后台不一致，
    # 说明数据对不上，宁可拦住不发客户群、只告警管理员群让技术排查。
    request_ad = (body.ad_info or "").strip()
    sheet_ad = (project.adjust_key or "").strip()
    if request_ad and sheet_ad and request_ad.casefold() != sheet_ad.casefold():
        alerted = await alert_ad_conflict(
            app, project=project, request_ad_info=request_ad
        )
        raise HTTPException(
            status_code=409,
            detail={
                "message": "ad_info conflict: not sent to customer groups",
                "project_id": project.project_id,
                "sheet_ad_info": sheet_ad,
                "request_ad_info": request_ad,
                "admin_alerted": bool(alerted),
            },
        )
    # 冲突已在上一步拦掉；这里能落到发送的都是一致或后台为空 → 以后台为准
    ad_info = sheet_ad or request_ad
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

    delivery = await deliver(
        app,
        bot_service=bot_service,
        chat_ids=chat_ids,
        text=text,
        dedup_key=key,
        notify_id=body.notify_id,
        project_id=project.project_id,
    )
    sent = delivery["sent"]
    failed = delivery["failed"]
    errors = delivery["errors"]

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

    # 消息已经发到客户群了 → 把项目状态改成「对方验收中」。多群也只改一次；
    # 写失败只记日志 + 告警管理员群，绝不影响这次通知的结果。
    status_updated = await _mark_client_review(app, project.project_id)

    return {
        "ok": True,
        "deduped": False,
        "project_id": project.project_id,
        "project_name": project.project_name,
        "matched_by": result.mode,
        "chat_ids": chat_ids,
        "sent": sent,
        "failed": failed,
        "status_updated": status_updated,
        "message_preview": text,
    }


async def _mark_client_review(app, project_id: str) -> bool:
    """把状态写成「对方验收中」。返回是否真的改了（失败/已是对的状态都返回 False）。"""
    try:
        result = await set_project_status(
            app, project_id, value=STATUS_CLIENT_REVIEW, actor="notify-api"
        )
    except Exception:  # noqa: BLE001 —— set_project_status 本身不抛，这里只是兜底
        log.exception("status write crashed for notify (project=%s)", project_id)
        return False
    if result.ok:
        return result.written
    log.warning(
        "notify: 状态写回失败 project=%s target=%s error=%s",
        project_id, STATUS_CLIENT_REVIEW, result.error,
    )
    try:
        await alert_status_write_failed(
            app,
            project_id=project_id,
            target_status=STATUS_CLIENT_REVIEW,
            error=result.error or "unknown error",
            actor="notify-api",
        )
    except Exception:  # noqa: BLE001 —— 告警失败也不能让通知接口报错
        log.exception("notify: 状态写回告警失败 project=%s", project_id)
    return False
