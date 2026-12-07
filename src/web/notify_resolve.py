"""通知接口的"项目解析 + 群解析"步骤。

从 notify_service.py 拆出来：那边管编排，这边管把请求变成
"哪个项目 + 发到哪些群"，以及各种不该继续的判定（409 歧义、404 匹配不到）。
"""
from __future__ import annotations

import asyncio
import logging

from fastapi import HTTPException

from src.web.notify_alerts import alert_unmatched
from src.web.notify_match import match_project

log = logging.getLogger(__name__)


async def resolve_project(app, body, apk_url: str):
    """在项目列表里定位请求指的项目。

    Raises:
        HTTPException: 503 cache 未就绪 / 409 歧义或标识冲突 /
                       404 匹配不到（会先告警管理员群）。
    """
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
        # 匹配不到项目：通知没落地 → 告警管理员群，再回 404。
        # 告警失败不影响 404 语义（调用方仍需知道没发出去）。
        alerted = await alert_unmatched(
            app,
            project_id=body.project_id,
            package_name=body.package_name,
            apk_url=apk_url,
        )
        raise HTTPException(
            status_code=404,
            detail={
                "message": "project not found",
                "admin_alerted": bool(alerted),
            },
        )
    return result


async def resolve_chat_ids(app, project) -> list[str]:
    """取该项目的启用客户群 chat_id。

    Raises:
        HTTPException: 503 mapping_repo 未配置 / 502 读映射表失败 /
                       404 项目没有关联客户群。
    """
    mapping_repo = getattr(app.state, "mapping_repo", None)
    if mapping_repo is None:
        raise HTTPException(status_code=503, detail="mapping repo not configured")
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        log.exception("mapping load failed for notify")
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")

    chat_ids = []
    for m in mappings:
        if m.project_id != project.project_id:
            continue
        if not m.enabled:
            continue
        cid = (m.chat_id or "").strip()
        if cid and cid not in chat_ids:
            chat_ids.append(cid)
    if not chat_ids:
        raise HTTPException(
            status_code=404,
            detail=f"no enabled customer group mapped for project {project.project_id}",
        )
    return chat_ids
