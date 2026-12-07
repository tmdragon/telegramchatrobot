"""对外 KEY 查询接口（/api/v1）。

外部系统拿一把全局 KEY，直接查单个项目的详细信息：
项目名称 / 开关服地址 / ADJUST KEY / 包名 / B 入口名称。

只读、只吐这几个字段 —— 状态、群、支付等内部信息一律不外泄。
没配 public_api_key 时整套路由不注册（见 web/app.py），外部访问不到。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

router = APIRouter(prefix="/api/v1", tags=["public"])


def require_api_key(request: Request) -> None:
    """校验 KEY。

    缺失 → 401 missing api key；不匹配 → 401 invalid api key。
    KEY 提取与比对逻辑在 src/web/auth.py（跟通知接口共用）。
    """
    from src.web.auth import require_key

    expected = getattr(request.app.state, "public_api_key", "")
    require_key(request, expected)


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
