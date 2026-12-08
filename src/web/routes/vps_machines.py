"""VPS 管理：机器列表页 + 接口。

鉴权沿用提审工作台那套（会话 cookie 或 `X-Review-API-Key`），页面未登录跳 `/review/login`。
机器表是机器的唯一来源；占用判定只在 :mod:`src.web.vps_occupancy` 里做一次。

接口：
- ``GET  /api/vps/machines``            列表（密码打码）
- ``POST /api/vps/machines``            新增（可先 parse）
- ``POST /api/vps/machines/parse``      粘贴分享内容 → 预填字段
- ``POST /api/vps/machines/{id}/bind``  绑定项目 / ``/unbind`` 解绑
- ``DELETE /api/vps/machines/{id}``     删除（占用中拒绝）
- ``GET  /api/vps/machines/{id}/password`` 显示完整访问密码（写审计）
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from src.models.review import ReviewAudit
from src.web.review_auth import SESSION_COOKIE, authenticate
from src.web.vps_occupancy import machine_occupancy
from src.web.vps_share_link import (
    PROVIDER_EXTERNAL,
    PROVIDER_LABELS,
    parse_share_text,
)

router = APIRouter(prefix="/api/vps")
pages = APIRouter()

_MASK = "••••••"


class MachineBody(BaseModel):
    provider: str
    share_url: str
    password: str
    external_no: Optional[str] = None
    note: Optional[str] = None
    expires_at: Optional[str] = None


class ParseBody(BaseModel):
    text: str


class BindBody(BaseModel):
    project_id: str


def _identity(request: Request) -> tuple[str, str | None]:
    identity = authenticate(
        request.app.state.store,
        getattr(request.app.state, "review_api_key", ""),
        request.headers.get("x-review-api-key"),
        request.cookies.get(SESSION_COOKIE),
    )
    if identity is None:
        raise HTTPException(status_code=401, detail="review API authentication required")
    return identity


def _machines(request: Request):
    store = getattr(request.app.state, "vps_machine_store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="vps machine store not configured")
    return store


def _occupancy_map(request: Request) -> dict[str, dict]:
    cache = getattr(request.app.state, "cache", None)
    projects = {p.project_id: p for p in (cache.list_projects() if cache else [])}
    tasks = request.app.state.store.list_review_tasks()
    bindings = _machines(request).all_bindings()
    return {
        machine_id: machine_occupancy(
            machine_id=machine_id, bindings=bindings,
            projects_by_id=projects, tasks=tasks,
        )
        for machine_id in bindings
    }


def _view(machine: dict, occupancy: dict, projects: list[str]) -> dict:
    return {
        "machine_id": machine["machine_id"],
        "provider": machine["provider"],
        "provider_label": PROVIDER_LABELS.get(machine["provider"], machine["provider"]),
        "external_no": machine["external_no"] or "",
        "share_url": machine["share_url"],
        "password_masked": _MASK if machine["password"] else "",
        "has_password": bool(machine["password"]),
        "note": machine["note"] or "",
        "enabled": machine["enabled"],
        "projects": projects,
        "occupied": occupancy["occupied"],
        "occupying_projects": occupancy["projects"],
        "occupying_reasons": occupancy["reasons"],
    }


@router.get("/machines")
def list_machines(request: Request):
    _identity(request)
    store = _machines(request)
    occupancy = _occupancy_map(request)
    bindings = store.all_bindings()
    return {
        "machines": [
            _view(m, occupancy.get(m["machine_id"], {"occupied": False, "projects": [], "reasons": {}}),
                  bindings.get(m["machine_id"], []))
            for m in store.list_machines()
        ]
    }


@router.post("/machines/parse")
async def parse_machine(request: Request):
    _identity(request)
    body = await _json_body(request, ParseBody)
    return parse_share_text(body.text)


@router.post("/machines/import-from-sheet")
def import_from_sheet(request: Request):
    """把表格里已有的 VPS 单元格导入成机器并绑定项目（一次性迁移用）。

    只导入「还没绑机器」的项目；已经绑了的一律跳过，不会重复建。
    """
    _identity(request)
    store = _machines(request)
    cache = getattr(request.app.state, "cache", None)
    bound = {
        project_id
        for machine_id, projects in store.all_bindings().items()
        for project_id in projects
    }
    created, skipped = [], []
    for project in (cache.list_projects() if cache else []):
        if project.project_id in bound:
            skipped.append(project.project_id)
            continue
        cell = next(
            (
                field
                for sheet in project.sheets
                for field in sheet.fields
                if field.recognized_as == "vps_info" and str(field.value or "").strip()
            ),
            None,
        )
        if cell is None:
            skipped.append(project.project_id)
            continue
        parsed = parse_share_text(str(cell.value))
        if not parsed["ok"] or not parsed["share_url"] or not parsed["password"]:
            skipped.append(project.project_id)
            continue
        machine = store.create(
            provider=parsed["provider"] or PROVIDER_EXTERNAL,
            share_url=parsed["share_url"],
            password=parsed["password"],
            external_no=parsed["external_no"],
            note="从表格导入",
            expires_at=parsed["expires_at"],
        )
        store.bind(machine["machine_id"], project.project_id)
        created.append({"machine_id": machine["machine_id"], "project_id": project.project_id})
    return {"ok": True, "created": created, "skipped": skipped}


@router.post("/machines", status_code=201)
async def create_machine(request: Request):
    _identity(request)
    body = await _json_body(request, MachineBody)
    provider = body.provider if body.provider in PROVIDER_LABELS else PROVIDER_EXTERNAL
    if not body.share_url.strip():
        raise HTTPException(status_code=400, detail="share_url is required")
    if not body.password.strip():
        raise HTTPException(status_code=400, detail="password is required")
    machine = _machines(request).create(
        provider=provider,
        share_url=body.share_url.strip(),
        password=body.password.strip(),
        external_no=(body.external_no or "").strip() or None,
        note=(body.note or "").strip() or None,
        expires_at=body.expires_at,
    )
    return _view(machine, {"occupied": False, "projects": [], "reasons": {}}, [])


@router.post("/machines/{machine_id}/bind")
async def bind_machine(request: Request, machine_id: str):
    _identity(request)
    body = await _json_body(request, BindBody)
    store = _machines(request)
    if store.get(machine_id) is None:
        raise HTTPException(status_code=404, detail="machine not found")
    store.bind(machine_id, body.project_id.strip())
    return {"ok": True, "projects": store.projects_of(machine_id)}


@router.post("/machines/{machine_id}/unbind")
async def unbind_machine(request: Request, machine_id: str):
    _identity(request)
    body = await _json_body(request, BindBody)
    store = _machines(request)
    if store.get(machine_id) is None:
        raise HTTPException(status_code=404, detail="machine not found")
    store.unbind(machine_id, body.project_id.strip())
    return {"ok": True, "projects": store.projects_of(machine_id)}


@router.delete("/machines/{machine_id}")
def delete_machine(request: Request, machine_id: str):
    _identity(request)
    store = _machines(request)
    machine = store.get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    occupancy = _occupancy_map(request).get(
        machine_id, {"occupied": False, "projects": [], "reasons": {}}
    )
    if occupancy["occupied"]:
        raise HTTPException(
            status_code=409,
            detail=f"机器正在被占用（{', '.join(occupancy['projects'])}），请先解绑或等审核结束",
        )
    store.soft_delete(machine_id)
    return {"ok": True, "machine_id": machine_id}


@router.get("/machines/{machine_id}/password")
def reveal_password(request: Request, machine_id: str):
    actor, actor_id = _identity(request)
    store = _machines(request)
    machine = store.get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    # 看凭据要留痕：谁、什么时候、看了哪台。
    request.app.state.store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"vps:{machine_id}", actor, "vps_password_revealed",
            datetime.now(timezone.utc), actor_id=actor_id,
        )
    )
    return {"machine_id": machine_id, "password": machine["password"]}


async def _json_body(request: Request, model):
    try:
        return model.model_validate(await request.json())
    except Exception:
        raise HTTPException(status_code=422, detail="invalid JSON request body") from None


@pages.get("/vps", response_class=HTMLResponse)
def vps_page(request: Request):
    identity = authenticate(
        request.app.state.store,
        getattr(request.app.state, "review_api_key", ""),
        request.headers.get("x-review-api-key"),
        request.cookies.get(SESSION_COOKIE),
    )
    if identity is None:
        return RedirectResponse("/review/login?next=/vps", status_code=303)
    return request.app.state.templates.TemplateResponse(
        request=request, name="vps_machines.html", context={"page_name": "vps"}
    )
