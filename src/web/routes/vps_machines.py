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
from src.web.vps_occupancy import machine_occupancy, project_occupancy_detail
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
    project_ids: list[str] = []
    rebind: bool = False


class ParseBody(BaseModel):
    text: str


class BindBody(BaseModel):
    project_id: str
    rebind: bool = False


class ProjectsBody(BaseModel):
    project_ids: list[str]
    rebind: bool = False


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


def _project_details(request: Request, machine_id: str) -> list[dict]:
    """这台机器绑定的每个项目：编号 + 当前状态 + 占用/空闲 + 原因。"""
    cache = getattr(request.app.state, "cache", None)
    projects_by_id = {p.project_id: p for p in (cache.list_projects() if cache else [])}
    tasks = request.app.state.store.list_review_tasks()
    bound = _machines(request).projects_of(machine_id)
    return [
        project_occupancy_detail(pid, projects_by_id.get(pid), tasks) for pid in bound
    ]


def _apply_projects(request: Request, machine_id: str, project_ids: list[str], rebind: bool) -> list[str]:
    """把机器的项目绑定改成 ``project_ids``（去重、校验存在性、处理「一项目一机器」）。

    - 编号在项目列表里不存在 → 400，并指出是哪些编号（绝不静默建绑不上的记录）。
    - 编号已经绑在**别的**机器上 → 未显式 ``rebind`` 时 409，把冲突列出来让页面确认；
      ``rebind=True`` 时从旧机器摘掉再绑到这台（不会静默覆盖）。
    """
    store = _machines(request)
    wanted: list[str] = []
    for pid in project_ids:
        pid = (pid or "").strip()
        if pid and pid not in wanted:
            wanted.append(pid)
    cache = getattr(request.app.state, "cache", None)
    known = {p.project_id for p in (cache.list_projects() if cache else [])}
    unknown = [pid for pid in wanted if pid not in known]
    if unknown:
        raise HTTPException(
            status_code=400,
            detail={"message": "项目编号不存在", "unknown_projects": unknown},
        )
    bindings = store.all_bindings()
    # all_bindings 是 machine→projects，这里要 project→machines，自己反查一遍。
    project_to_machines: dict[str, list[str]] = {}
    for machine, projects in bindings.items():
        for pid in projects:
            project_to_machines.setdefault(pid, []).append(machine)
    conflicts = [
        {"project_id": pid, "current_machine_id": other}
        for pid in wanted
        for other in project_to_machines.get(pid, [])
        if other != machine_id
    ]
    if conflicts and not rebind:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "这些项目已经绑在别的机器上",
                "conflicts": conflicts,
                "hint": "确认改绑后，旧机器将不再关联这些项目",
            },
        )
    for pid in wanted:
        for other in project_to_machines.get(pid, []):
            if other != machine_id:
                store.unbind(other, pid)
    current = set(store.projects_of(machine_id))
    for pid in current - set(wanted):
        store.unbind(machine_id, pid)
    for pid in wanted:
        store.bind(machine_id, pid)
    return wanted


@router.get("/machines")
def list_machines(request: Request):
    _identity(request)
    store = _machines(request)
    occupancy = _occupancy_map(request)
    bindings = store.all_bindings()
    machines = []
    for m in store.list_machines():
        view = _view(
            m,
            occupancy.get(m["machine_id"], {"occupied": False, "projects": [], "reasons": {}}),
            bindings.get(m["machine_id"], []),
        )
        view["project_details"] = _project_details(request, m["machine_id"])
        machines.append(view)
    return {"machines": machines}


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
    # 先校验/处理项目绑定（编号不存在、已被别的机器占用都要先报错），再建机器。
    if body.project_ids:
        _validate_projects_only(request, body.project_ids, body.rebind)
    machine = _machines(request).create(
        provider=provider,
        share_url=body.share_url.strip(),
        password=body.password.strip(),
        external_no=(body.external_no or "").strip() or None,
        note=(body.note or "").strip() or None,
        expires_at=body.expires_at,
    )
    if body.project_ids:
        _apply_projects(request, machine["machine_id"], body.project_ids, body.rebind)
    return _view(
        machine,
        {"occupied": False, "projects": [], "reasons": {}},
        _machines(request).projects_of(machine["machine_id"]),
    )


def _validate_projects_only(request: Request, project_ids: list[str], rebind: bool) -> None:
    """建机器之前先把项目编号校验一遍（存在性 + 是否已绑别的机器）。"""
    store = _machines(request)
    wanted: list[str] = []
    for pid in project_ids:
        pid = (pid or "").strip()
        if pid and pid not in wanted:
            wanted.append(pid)
    cache = getattr(request.app.state, "cache", None)
    known = {p.project_id for p in (cache.list_projects() if cache else [])}
    unknown = [pid for pid in wanted if pid not in known]
    if unknown:
        raise HTTPException(
            status_code=400, detail={"message": "项目编号不存在", "unknown_projects": unknown}
        )
    project_to_machines: dict[str, list[str]] = {}
    for machine, projects in store.all_bindings().items():
        for pid in projects:
            project_to_machines.setdefault(pid, []).append(machine)
    conflicts = [
        {"project_id": pid, "current_machine_id": other}
        for pid in wanted
        for other in project_to_machines.get(pid, [])
    ]
    if conflicts and not rebind:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "这些项目已经绑在别的机器上",
                "conflicts": conflicts,
                "hint": "确认改绑后，旧机器将不再关联这些项目",
            },
        )


@router.put("/machines/{machine_id}/projects")
async def set_machine_projects(request: Request, machine_id: str):
    """编辑机器关联的项目（整表覆盖：增、删都在这里做）。"""
    _identity(request)
    body = await _json_body(request, ProjectsBody)
    if _machines(request).get(machine_id) is None:
        raise HTTPException(status_code=404, detail="machine not found")
    wanted = _apply_projects(request, machine_id, body.project_ids, body.rebind)
    return {"ok": True, "machine_id": machine_id, "projects": wanted,
            "details": _project_details(request, machine_id)}


@router.post("/machines/{machine_id}/bind")
async def bind_machine(request: Request, machine_id: str):
    """给机器**加**一个项目（保留已有绑定）；一项目一机器，已绑别处要显式确认改绑。"""
    _identity(request)
    body = await _json_body(request, BindBody)
    store = _machines(request)
    if store.get(machine_id) is None:
        raise HTTPException(status_code=404, detail="machine not found")
    wanted = list(dict.fromkeys(store.projects_of(machine_id) + [body.project_id.strip()]))
    _apply_projects(request, machine_id, wanted, body.rebind)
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
