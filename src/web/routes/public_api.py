"""对外 KEY 查询接口（/api/v1）。

外部系统拿一把全局 KEY，直接查单个项目的详细信息：
项目名称 / 开关服地址 / ADJUST KEY / 包名 / B 入口名称。

只读、只吐这几个字段 —— 状态、群、支付等内部信息一律不外泄。
没配 public_api_key 时整套路由不注册（见 web/app.py），外部访问不到。
"""
from __future__ import annotations

import hmac
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request

router = APIRouter(prefix="/api/v1", tags=["public"])


def _extract_key(request: Request) -> Optional[str]:
    """从三种位置取 KEY：Authorization: Bearer / X-API-Key / ?key=。

    顺序即优先级。都没给返回 None。
    """
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        candidate = auth[len("bearer "):].strip()
        if candidate:
            return candidate
    header_key = (request.headers.get("X-API-Key") or "").strip()
    if header_key:
        return header_key
    query_key = (request.query_params.get("key") or "").strip()
    if query_key:
        return query_key
    return None


def require_api_key(request: Request) -> None:
    """校验 KEY。

    缺失 → 401 missing api key；不匹配 → 401 invalid api key。
    用 compare_digest 做常量时间比较，避免时序侧信道（key 逐字符猜）。
    """
    expected = getattr(request.app.state, "public_api_key", "")
    provided = _extract_key(request)
    if not provided:
        raise HTTPException(status_code=401, detail="missing api key")
    # 按 utf-8 字节比：str 版本的 compare_digest 不接受非 ASCII，会抛 TypeError
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid api key")


@router.get("/projects/{project_id}", dependencies=[Depends(require_api_key)])
async def get_public_project(request: Request, project_id: str):
    """返回单个项目的对外信息。

    数据来自内存 cache（后台定时从 Sheets 刷新），不实时打 Google API。
    - 503 cache not ready：cache 还没拉到数据
    - 404 project not found：项目编号不存在
    """
    cache = getattr(request.app.state, "cache", None)
    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache not ready")
    p = cache.get(project_id)
    if p is None:
        # 项目编号先做大小写不敏感精确匹配，再按编号子串做模糊匹配。
        query = project_id.casefold()
        projects = cache.list_projects()
        exact = next(
            (item for item in projects if item.project_id.casefold() == query),
            None,
        )
        if exact is not None:
            p = exact
        else:
            candidates = sorted(
                (item for item in projects if query in item.project_id.casefold()),
                key=lambda item: item.project_id,
            )
            if len(candidates) > 1:
                raise HTTPException(
                    status_code=409,
                    detail={
                        "message": "ambiguous project_id",
                        "candidates": [item.project_id for item in candidates],
                    },
                )
            if candidates:
                p = candidates[0]
    if p is None:
        raise HTTPException(status_code=404, detail="project not found")
    return {
        "project_id": p.project_id,
        "project_name": p.project_name,
        "open_service_url": p.open_service_url,
        "adjust_key": p.adjust_key,
        "package_name": p.package_name,
        "b_entry_name": p.b_entry_name,
    }
