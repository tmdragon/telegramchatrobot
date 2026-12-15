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
- ``PUT  /api/vps/machines/{id}/dev-account`` 编辑开发者账号信息（邮箱/公司名字/地址，写审计）
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Optional
from uuid import uuid4

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from pydantic import BaseModel

from src.models.review import ReviewAudit
from src.models.status import StatusCode
from src.store.vps_dev_account import DEV_ACCOUNT_COLUMNS, clean
from src.web.customer_source import distribution, source_of
from src.web.review_auth import SESSION_COOKIE, authenticate
from src.web.vps_expiry import expiry_state
from src.web.vps_occupancy import (
    machine_occupancy,
    project_occupancy_detail,
    project_status_label,
)
from src.web.vps_info import access_password_problem
from src.web.vps_share_link import (
    PROVIDER_EXTERNAL,
    PROVIDER_LABELS,
    parse_share_text,
)

router = APIRouter(prefix="/api/vps")
pages = APIRouter()

_MASK = "••••••"

# 「关联项目」下拉只列这个状态的项目：机器是给提审用的（下载 AAB、校验 SHA256、
# 人工传 Play Console），更早的状态用不到机器，过了审就该放掉。
_PICKER_STATUS = StatusCode.WAITING_SUBMIT.value


class MachineBody(BaseModel):
    provider: str
    share_url: str
    password: str
    external_no: Optional[str] = None
    note: Optional[str] = None
    expires_at: Optional[str] = None
    # 这台机器对应的谷歌开发者账号企业信息：都可留空，只去首尾空格，不校验格式。
    dev_email: Optional[str] = None
    dev_company: Optional[str] = None
    dev_address: Optional[str] = None
    project_ids: list[str] = []
    rebind: bool = False


class DevAccountBody(BaseModel):
    """编辑机器的开发者账号信息：邮箱 / 公司名字 / 地址。

    **带了才改**（带空串 = 清空），没带的保持原值；三个字段都可以留空。
    只做首尾空格清理，不做格式校验（邮箱不校验、地址不拆分）。
    隐私政策生成器（freeprivacypolicy.com）表单对应：dev_company → business name、
    dev_address → address、dev_email → 接收政策的邮箱；国家由用户写进地址里，
    州/邦固定取生成器下拉第一项，不存。
    """

    dev_email: Optional[str] = None
    dev_company: Optional[str] = None
    dev_address: Optional[str] = None


class ParseBody(BaseModel):
    text: str


class BindBody(BaseModel):
    project_id: str
    rebind: bool = False


class ProjectsBody(BaseModel):
    project_ids: list[str]
    rebind: bool = False


class SharePreviewBody(BaseModel):
    text: str


class SourcePreviewBody(BaseModel):
    project_ids: list[str] = []


class CredentialsBody(BaseModel):
    """更新机器凭据：只带了的字段才改，没带的保持原值（不要清空）。"""

    share_url: Optional[str] = None
    password: Optional[str] = None
    expires_at: Optional[str] = None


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
        # 客户来源分布：只提示，不拦绑定（阈值只在 src/web/customer_source.py 里定义）。
        "source_dist": distribution(projects),
        "occupied": occupancy["occupied"],
        "occupying_projects": occupancy["projects"],
        "occupying_reasons": occupancy["reasons"],
        "expires_at": machine.get("expires_at"),
        "expiry": expiry_state(machine.get("expires_at")),
        # 开发者账号企业信息：老机器没填就是空串，不会因为空值拦任何操作。
        "dev_email": machine.get("dev_email") or "",
        "dev_company": machine.get("dev_company") or "",
        "dev_address": machine.get("dev_address") or "",
    }


def _occupancy_context(request: Request) -> tuple[dict, list, dict]:
    """占用判定要的三份数据：项目快照、任务表、机器→项目绑定。

    抽出来只为让列表页**只查一次**：原先 ``list_machines`` 每台机器都重查一遍
    （19 台机器 ≈ 20 次全表 review_task 查询 + 19 次绑定查询 + 20 次项目遍历）。
    数据内容与原先逐台查出来的完全一样，只是查的次数少了。
    """
    cache = getattr(request.app.state, "cache", None)
    projects = {p.project_id: p for p in (cache.list_projects() if cache else [])}
    tasks = request.app.state.store.list_review_tasks()
    bindings = _machines(request).all_bindings()
    return projects, tasks, bindings


def _occupancy_map(request: Request) -> dict[str, dict]:
    projects, tasks, bindings = _occupancy_context(request)
    return {
        machine_id: machine_occupancy(
            machine_id=machine_id, bindings=bindings,
            projects_by_id=projects, tasks=tasks,
        )
        for machine_id in bindings
    }


def _project_details_from(bound: list[str], projects_by_id: dict, tasks: list) -> list[dict]:
    """一台机器绑定的每个项目：编号 + 当前状态 + 占用/空闲 + 原因。

    ``bound`` 用 ``all_bindings()`` 的结果替代逐台 ``projects_of(machine_id)``：
    前者是 ``ORDER BY machine_id, project_id``、后者是 ``WHERE machine_id=? ORDER BY
    project_id``，同一台机器取到的 project_id 列表完全一致（都按 project_id 升序）。
    """
    return [
        project_occupancy_detail(pid, projects_by_id.get(pid), tasks) for pid in bound
    ]


def _project_details(request: Request, machine_id: str) -> list[dict]:
    """这台机器绑定的每个项目：编号 + 当前状态 + 占用/空闲 + 原因（单台用）。"""
    projects_by_id, tasks, _ = _occupancy_context(request)
    return _project_details_from(
        _machines(request).projects_of(machine_id), projects_by_id, tasks
    )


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
    # 三份数据只查一次，供 19 台机器共用（原先每台机器各查一遍）。
    projects_by_id, tasks, bindings = _occupancy_context(request)
    occupancy = {
        machine_id: machine_occupancy(
            machine_id=machine_id, bindings=bindings,
            projects_by_id=projects_by_id, tasks=tasks,
        )
        for machine_id in bindings
    }
    machines = []
    for m in store.list_machines():
        mid = m["machine_id"]
        view = _view(
            m,
            occupancy.get(mid, {"occupied": False, "projects": [], "reasons": {}}),
            bindings.get(mid, []),
        )
        view["project_details"] = _project_details_from(
            bindings.get(mid, []), projects_by_id, tasks
        )
        machines.append(view)
    return {"machines": machines}


@router.get("/projects/search")
def search_projects(request: Request, q: str = "", limit: int = 20):
    """「关联项目」下拉的候选（给 VPS 管理页的搜索框用）。

    机器是给提审用的，所以候选有硬规则：

    - **只有「等待提审」的项目能选**（更早的状态用不到机器，过了审就该放掉）；
    - **已经绑了机器的项目默认不出现**（一个项目只能绑一台机器）；
    - **改绑兜底**：敲**完整**项目编号时，已绑机器的项目仍会作为候选返回，
      标出 ``bound_machine_ids``、``rebind=True``，并排在候选最后；点选后照旧走
      409 → 确认框 → 改绑，取消什么都不动。

    被规则拦下的命中项放在 ``blocked`` 里（只用于给用户解释为什么搜不到，不进候选）。
    数据来源与占用判定完全一致：``app.state.cache`` 里的项目快照，不另拉一份。
    """
    _identity(request)
    needle = (q or "").strip().lower()
    limit = max(1, min(int(limit or 20), 50))
    if not needle:
        return {"items": [], "total": 0, "limit": limit, "blocked": [], "blocked_total": 0}
    cache = getattr(request.app.state, "cache", None)
    matched = [
        p for p in (cache.list_projects() if cache else [])
        if needle in (p.project_id or "").lower()
    ]
    matched.sort(key=lambda p: p.project_id)
    project_to_machines: dict[str, list[str]] = {}
    for machine_id, projects in _machines(request).all_bindings().items():
        for pid in projects:
            project_to_machines.setdefault(pid, []).append(machine_id)

    def _entry(project) -> dict:
        status = getattr(getattr(project, "status", None), "value",
                         getattr(project, "status", None))
        return {
            "project_id": project.project_id,
            "project_name": project.project_name or "",
            "status": status or "",
            "status_label": project_status_label(project),
            "source": source_of(project.project_id),
            "bound_machine_ids": sorted(project_to_machines.get(project.project_id, [])),
        }

    items: list[dict] = []
    fallback: list[dict] = []
    blocked: list[dict] = []
    for project in matched:
        entry = _entry(project)
        if entry["status"] != _PICKER_STATUS:
            entry["reason"] = "status"
            blocked.append(entry)
            continue
        if not entry["bound_machine_ids"]:
            items.append(entry)
            continue
        if needle == (project.project_id or "").lower():
            entry["rebind"] = True
            fallback.append(entry)
        else:
            entry["reason"] = "bound"
            blocked.append(entry)
    items.extend(fallback)  # 已绑机器的兜底候选永远排在最后
    return {
        "items": items[:limit],
        "total": len(items),
        "limit": limit,
        "blocked": blocked[:limit],
        "blocked_total": len(blocked),
    }


@router.get("/projects/{project_id}/machines")
def machines_of_project(request: Request, project_id: str):
    """这个项目绑了哪些机器 + 每台是空闲还是忙碌。

    提审工作台选完项目要立刻看到这些（没机器就不该点「创建任务」）。字段与机器列表页
    完全一致（同一个 :func:`_view` / :func:`machine_occupancy`），密码只给打码值；
    要看明文走 ``/machines/{id}/password``（那边写审计）。
    """
    _identity(request)
    store = _machines(request)
    projects_by_id, tasks, bindings = _occupancy_context(request)
    machines = []
    for machine in store.machines_of_project(project_id):
        mid = machine["machine_id"]
        machines.append(_view(
            machine,
            machine_occupancy(
                machine_id=mid, bindings=bindings,
                projects_by_id=projects_by_id, tasks=tasks,
            ),
            bindings.get(mid, []),
        ))
    return {"project_id": project_id, "machines": machines, "count": len(machines)}


@router.post("/sources/preview")
async def preview_sources(request: Request):
    """按当前选中的项目算来源分布 —— **只提示，不拦绑定**。

    「添加机器」「编辑项目」的选择器每次增删标签都调它，规则与列表页完全一致。
    """
    _identity(request)
    body = await _json_body(request, SourcePreviewBody)
    ids = list(dict.fromkeys((pid or "").strip() for pid in body.project_ids))
    ids = [pid for pid in ids if pid]
    return {
        "sources": {pid: source_of(pid) for pid in ids},
        "distribution": distribution(ids),
    }


@router.post("/machines/{machine_id}/credentials/preview")
async def preview_credentials(request: Request, machine_id: str):
    """粘贴的分享内容 → 预览（不写库）。解析不出的字段让用户手工补，不静默丢掉。"""
    _identity(request)
    machine = _machines(request).get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    body = await _json_body(request, SharePreviewBody)
    parsed = parse_share_text(body.text)
    missing = [key for key in ("share_url", "password") if not parsed.get(key)]
    return {
        "ok": parsed["ok"],
        "error": parsed.get("error") or "",
        "share_url": parsed.get("share_url") or "",
        "password": parsed.get("password") or "",
        "expires_at": parsed.get("expires_at"),
        "missing": missing,
        # 当前值只回「有没有」，不回明文；密码要显示请用列表里的「显示密码」。
        "current": {
            "has_share_url": bool(machine["share_url"]),
            "has_password": bool(machine["password"]),
            "expires_at": machine.get("expires_at"),
        },
    }


@router.put("/machines/{machine_id}/credentials")
async def update_credentials(request: Request, machine_id: str):
    """更新机器的访问链接 / 访问密码 / 有效期。**只带了的字段才改。**

    凭据变更要留痕：写审计（谁、哪台、什么时候、改了哪些字段），
    审计里**不记链接和密码明文**。
    """
    actor, actor_id = _identity(request)
    store = _machines(request)
    machine = store.get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    body = await _json_body(request, CredentialsBody)
    changes: dict[str, Any] = {}
    if body.share_url is not None and body.share_url.strip():
        changes["share_url"] = body.share_url.strip()
    if body.password is not None and body.password.strip():
        problem = access_password_problem(body.password)
        if problem:
            raise HTTPException(status_code=400, detail=f"访问密码不可用：{problem}")
        changes["password"] = body.password.strip()
    if body.expires_at is not None and body.expires_at.strip():
        changes["expires_at"] = body.expires_at.strip()
    if not changes:
        raise HTTPException(
            status_code=400,
            detail="没有可更新的字段：链接、密码、有效期至少给一个（留空表示不改）",
        )
    store.update(machine_id, **changes)
    request.app.state.store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"vps:{machine_id}", actor, "vps_credentials_updated",
            datetime.now(timezone.utc), actor_id=actor_id,
            after=",".join(sorted(changes)),
        )
    )
    updated = store.get(machine_id)
    return {
        "ok": True,
        "machine_id": machine_id,
        "updated_fields": sorted(changes),
        "expires_at": updated.get("expires_at"),
        "expiry": expiry_state(updated.get("expires_at")),
    }


@router.put("/machines/{machine_id}/dev-account")
async def update_dev_account(request: Request, machine_id: str):
    """编辑机器对应的谷歌开发者账号信息：邮箱 / 公司名字 / 地址。

    **带了才改**（带空串 = 清空），没带的保持原值；三个字段都可以留空。
    只做首尾空格清理，不做格式校验——邮箱不校验格式、地址不拆分。

    写审计：action ``vps_dev_account_updated``，``after`` 里**只记改了哪些字段名**，
    不记邮箱 / 公司名字 / 地址的内容（与凭据更新同一口径）。
    """
    actor, actor_id = _identity(request)
    store = _machines(request)
    machine = store.get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    body = await _json_body(request, DevAccountBody)
    changes = {
        key: clean(getattr(body, key))
        for key in DEV_ACCOUNT_COLUMNS
        if key in body.model_fields_set
    }
    if not changes:
        raise HTTPException(
            status_code=400,
            detail="没有可更新的字段：邮箱、公司名字、地址至少给一个",
        )
    store.update(machine_id, **changes)
    request.app.state.store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"vps:{machine_id}", actor, "vps_dev_account_updated",
            datetime.now(timezone.utc), actor_id=actor_id,
            after=",".join(sorted(changes)),
        )
    )
    updated = store.get(machine_id)
    return {
        "ok": True,
        "machine_id": machine_id,
        "updated_fields": sorted(changes),
        "dev_email": updated.get("dev_email") or "",
        "dev_company": updated.get("dev_company") or "",
        "dev_address": updated.get("dev_address") or "",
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
    problem = access_password_problem(body.password)
    if problem:
        raise HTTPException(status_code=400, detail=f"访问密码不可用：{problem}")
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
        dev_email=clean(body.dev_email),
        dev_company=clean(body.dev_company),
        dev_address=clean(body.dev_address),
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
def reveal_password(
    request: Request,
    machine_id: str,
    project_id: str | None = None,
    action: str = "reveal",
    source: str = "",
):
    """显示/复制机器的完整访问密码。**每次都写审计**（谁/会话、哪台机器、从哪个页面触发）。

    审计里只记编号，不记密码明文。``project_id`` 由项目详情页带上，方便追溯。

    ``action``：``reveal``（默认，原有「显示」按钮）/ ``copy``（「打开 VPS」自动复制）。
    ``source``：``detail`` 项目详情页 / ``list`` 机器列表页，只在 ``action=copy`` 时记进
    action 名（``vps_password_copied:<source>``），便于区分密码是从哪个页面流出的。
    不传这两个参数时行为与改动前完全一致（action 名仍是 ``vps_password_revealed``）。
    """
    actor, actor_id = _identity(request)
    store = _machines(request)
    machine = store.get(machine_id)
    if machine is None or machine["deleted"]:
        raise HTTPException(status_code=404, detail="machine not found")
    # 复制等于把密码给了人，和「显示」一样必须留痕；区别只在于记成哪个 action。
    if action == "copy":
        audit_action = "vps_password_copied:" + ((source or "").strip() or "unknown")
    else:
        audit_action = "vps_password_revealed"
    request.app.state.store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"vps:{machine_id}", actor, audit_action,
            datetime.now(timezone.utc), actor_id=actor_id,
            after=(project_id or "").strip() or None,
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
