"""页面路由（HTML）。"""
from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

from src.models.project import Field, Project, SheetView
from src.bot import templates as bot_templates
from src.web.mapping_cache import load_mappings

router = APIRouter()


def _hydrate_from_store(store, cfg) -> list[Project]:
    """冷启动：从 SQLite 快照反序列化出 Project 列表。

    每个 spreadsheet 一行快照；HeaderDetector 反推字段位置。
    若 cfg.spreadsheets 为空或 Store 无快照，返回空列表。
    """
    from src.sheets.parser import (
        ARTIFACT_URL_CANDIDATES,
        HeaderDetector,
        PROJECT_ID_CANDIDATES,
        PROJECT_NAME_CANDIDATES,
        STATUS_CANDIDATES,
        VPS_INFO_CANDIDATES,
        parse_project_id,
        parse_status,
    )

    projects: dict[str, Project] = {}
    for ss in cfg.spreadsheets:
        snap = store.load_latest_snapshot(ss.id, ss.name)
        if snap is None:
            continue
        fetched_at, rows_json, _ = snap
        rows = json.loads(rows_json)
        if not rows:
            continue
        headers = rows[0]
        detector = HeaderDetector(headers)
        pid_col = detector.find_column(PROJECT_ID_CANDIDATES)
        if pid_col is None:
            continue
        status_col = detector.find_column(STATUS_CANDIDATES)
        name_col = detector.find_column(PROJECT_NAME_CANDIDATES)
        # 冷启动也必须认出 vps_info：否则屏蔽与锁定都失效，凭据会明文出现在页面和接口里。
        vps_info_col = detector.find_column(VPS_INFO_CANDIDATES)
        # 冷启动也必须认出 artifact_url：产物落地要从这一列取下载链接，认不出就取不到。
        artifact_url_col = detector.find_column(ARTIFACT_URL_CANDIDATES)

        for row_idx, row in enumerate(rows[1:], start=2):
            if len(row) < len(headers):
                row = row + [""] * (len(headers) - len(row))
            pid = parse_project_id(row[pid_col - 1] if pid_col <= len(row) else None)
            if not pid:
                continue
            fields: list[Field] = []
            for col_idx, (header, value) in enumerate(zip(headers, row), start=1):
                recognized = None
                if col_idx == pid_col:
                    recognized = "project_id"
                elif status_col is not None and col_idx == status_col:
                    recognized = "status"
                elif name_col is not None and col_idx == name_col:
                    recognized = "project_name"
                elif vps_info_col is not None and col_idx == vps_info_col:
                    recognized = "vps_info"
                elif artifact_url_col is not None and col_idx == artifact_url_col:
                    recognized = "artifact_url"
                fields.append(Field(
                    name=header, value=value, column_index=col_idx,
                    row_index=row_idx, recognized_as=recognized,
                ))
            sv = SheetView(spreadsheet_id=ss.id, sheet_name=ss.name,
                           fields=fields, fetched_at=fetched_at)
            status = parse_status(row[status_col - 1]) if status_col and status_col <= len(row) else None
            name = (row[name_col - 1].strip() or None) if name_col and name_col <= len(row) else None

            if pid not in projects:
                projects[pid] = Project(
                    project_id=pid, project_name=name, status=status,
                    status_changed_at=fetched_at, sheets=[sv],
                )
            else:
                p = projects[pid]
                if name and not p.project_name:
                    p.project_name = name
                if status and p.status != status:
                    p.status = status
                    p.status_changed_at = fetched_at
                p.sheets.append(sv)
    return list(projects.values())


@router.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    app = request.app
    cache = app.state.cache
    cfg = app.state.cfg
    store = app.state.store
    templates = app.state.templates

    summaries: list[Any] = []
    if cache is not None and not cache.empty():
        # 已删除的行也渲染出来（默认由前端隐藏），勾选「显示已删除」就能看到并恢复。
        summaries = cache.list_summaries(include_deleted=True)
    else:
        # 冷启动：从 Store hydrate
        if cache is None:
            from src.web.cache import ProjectCache
            cache = ProjectCache()
            app.state.cache = cache
        projects = _hydrate_from_store(store, cfg)
        if projects:
            cache.replace(projects)
            # 软删除标记以库为准，冷启动也不能把已删除项目放回来。
            try:
                cache.set_deleted(store.list_deleted_project_ids())
            except Exception:  # noqa: BLE001
                pass
            summaries = cache.list_summaries(include_deleted=True)

    last_refresh = cache.last_refresh_at() if cache else None
    from src.bot import templates as bot_templates
    last_refresh_human = (
        last_refresh.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last_refresh else None
    )

    empty_state = (
        not summaries
    )
    error_banner_visible = empty_state  # cache 空 → 视为拉取失败

    # 「机器」列：整表批量取一次（机器表 + 绑定表各一遍），不逐行查。
    # 返回值不含密码明文——点「打开 VPS」时才按机器编号去取并写审计。
    from src.web.vps_project_machines import project_machine_map
    project_machines = project_machine_map(getattr(app.state, "vps_machine_store", None))

    return templates.TemplateResponse(
        request=request,
        name="overview.html",
        context={
            "page_name": "overview",
            "summaries": summaries,
            "project_machines": project_machines,
            "active_count": sum(1 for s in summaries if not getattr(s, "deleted", False)),
            "deleted_count": sum(1 for s in summaries if getattr(s, "deleted", False)),
            "last_refresh_at": last_refresh.isoformat() if last_refresh else None,
            "last_refresh_human": last_refresh_human,
            "errors": ["无法连接 Google Sheets，检查凭证"] if error_banner_visible else [],
        },
    )


@router.get("/shell", response_class=HTMLResponse)
async def shell_page(request: Request):
    """内部页签外壳。

    左侧菜单点开的页面都在这里的 iframe 里开成页签：切页签不丢页面状态
    （填了一半的表单 / 滚动位置 / 筛选排序），已开的页签存在浏览器 localStorage，
    F5 之后照样恢复。页面地址本身照旧可以直接打开（行为不变），只是从页面里
    点左侧菜单会进到这里。

    状态栏由 shell-status.js 接管，只作用于当前页签。
    """
    templates = request.app.state.templates
    return templates.TemplateResponse(
        request=request,
        name="shell.html",
        context={"page_name": "shell", "last_refresh_at": None, "errors": []},
    )


@router.get("/project/{project_id}", response_class=HTMLResponse)
async def project_detail(request: Request, project_id: str):
    app = request.app
    cache = app.state.cache
    templates = app.state.templates

    p = cache.get(project_id) if cache else None
    if p is None:
        return templates.TemplateResponse(
            request=request, name="404.html",
            context={"page_name": "404", "project_id": project_id,
                     "last_refresh_at": None, "last_refresh_human": None,
                     "errors": []},
            status_code=404,
        )

    dwell = 0
    if p.status_changed_at:
        from datetime import datetime, timezone
        dwell = max(0, int((datetime.now(timezone.utc) - p.status_changed_at).total_seconds()))
    last = cache.last_refresh_at() if cache else None
    last_human = (
        last.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last else None
    )

    # gp-packer-server 缓存的 hash(可能 None)
    store = app.state.store
    gp_hash = store.get_gp_packer_hash(project_id) if store else None

    # VPS 机器：机器表是唯一来源，详情页只做「选哪台」的绑定。
    machine_store = getattr(app.state, "vps_machine_store", None)
    vps_machines = []
    bound_machine_ids: list[str] = []
    bound_machines: list[dict] = []
    if machine_store is not None:
        from src.web.customer_source import distribution
        from src.web.vps_expiry import expiry_state
        from src.web.vps_share_link import PROVIDER_LABELS

        def _label(m: dict) -> str:
            text = f"{m['machine_id']} · {PROVIDER_LABELS.get(m['provider'], m['provider'])}"
            return f"{text} · {m['external_no']}" if m["external_no"] else text

        bindings = machine_store.all_bindings()
        for m in machine_store.list_machines():
            vps_machines.append({
                "machine_id": m["machine_id"],
                "label": _label(m),
                # 客户来源分布：只提示，不拦绑定。
                "source_dist": distribution(bindings.get(m["machine_id"], [])),
            })
        # 每次请求都现查绑定（SQLite，无缓存）——表格里那一格只读、不再作为呈现依据。
        for m in machine_store.machines_of_project(project_id):
            bound_machine_ids.append(m["machine_id"])
            bound_machines.append({
                "machine_id": m["machine_id"],
                "label": _label(m),
                "provider_label": PROVIDER_LABELS.get(m["provider"], m["provider"]),
                "external_no": m["external_no"] or "",
                # 链接按约定直接显示（默认口径）；密码只给「有没有」，明文要点显示才取。
                "share_url": m["share_url"],
                "has_password": bool(m["password"]),
                "expires_at": m.get("expires_at"),
                "expiry": expiry_state(m.get("expires_at")),
                "source_dist": distribution(bindings.get(m["machine_id"], [])),
            })

    return templates.TemplateResponse(
        request=request, name="project_detail.html",
        context={
            "page_name": "detail",
            "project": p,
            "dwell_seconds": dwell,
            "last_refresh_at": last.isoformat() if last else None,
            "last_refresh_human": last_human,
            "gp_hash": gp_hash,
            "vps_machines": vps_machines,
            "bound_machine_ids": bound_machine_ids,
            "bound_machines": bound_machines,
            "errors": [],
        },
    )


@router.get("/mappings", response_class=HTMLResponse)
async def mappings(request: Request):
    app = request.app
    mapping_repo = app.state.mapping_repo
    templates = app.state.templates
    cache = app.state.cache

    # mapping_repo.load_all 是同步 gspread → to_thread（缓存层内部已经 to_thread 了）
    try:
        mappings_list = await load_mappings(app, mapping_repo, "load_all")
    except Exception as e:  # noqa: BLE001
        return templates.TemplateResponse(
            request=request, name="mappings.html",
            context={
                "page_name": "mappings", "mappings": [],
                "last_refresh_at": None, "last_refresh_human": None,
                "errors": [f"无法读取映射表: {type(e).__name__}: {e}"],
            },
            status_code=200,
        )

    last = cache.last_refresh_at() if cache else None
    last_human = (
        last.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last else None
    )
    return templates.TemplateResponse(
        request=request, name="mappings.html",
        context={
            "page_name": "mappings", "mappings": mappings_list,
            "last_refresh_at": last.isoformat() if last else None,
            "last_refresh_human": last_human, "errors": [],
        },
    )


@router.get("/groups", response_class=HTMLResponse)
async def groups_page(request: Request):
    """群视角管理页:按 chat_id 聚合的群列表 + CRUD(完整)。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    templates = app.state.templates
    cache = app.state.cache

    try:
        groups_list = await load_mappings(app, mapping_repo, "load_all_grouped")
    except Exception as e:  # noqa: BLE001
        return templates.TemplateResponse(
            request=request, name="groups.html",
            context={
                "page_name": "groups", "groups": [], "projects": [],
                "last_refresh_at": None, "last_refresh_human": None,
                "errors": [f"无法读取映射表: {type(e).__name__}: {e}"],
            },
            status_code=200,
        )

    # 给"新增群"modal 用:从 cache 拿所有项目编号供下拉选
    projects = []
    if cache is not None:
        for p in cache.list_projects():
            projects.append({
                "project_id": p.project_id,
                "project_name": p.project_name or "",
                "package_name": p.package_name or "",
            })
        projects.sort(key=lambda x: x["project_id"])

    last = cache.last_refresh_at() if cache else None
    last_human = (
        last.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last else None
    )
    return templates.TemplateResponse(
        request=request, name="groups.html",
        context={
            "page_name": "groups", "groups": groups_list, "projects": projects,
            "last_refresh_at": last.isoformat() if last else None,
            "last_refresh_human": last_human, "errors": [],
        },
    )


@router.get("/online", response_class=HTMLResponse)
async def online_page(request: Request):
    """在架监控页面:只显示 PUBLISHED 项目,带在线状态。"""
    app = request.app
    cache = app.state.cache
    templates = app.state.templates

    items = []
    if cache is not None:
        for p in cache.list_projects():
            if p.status is None or p.status.value != "PUBLISHED":
                continue
            items.append({
                "project_id": p.project_id,
                "project_name": p.project_name or "",
                "store_url": p.store_url or "",
                "check_mode": p.check_mode,
                "proxy_country": p.proxy_country,
                "last_online_check_at": p.last_online_check_at,
                "last_online_check_result": p.last_online_check_result,
                "offline_pending_attempts": p.offline_pending_attempts,
                "published_at": p.published_at,
            })
    last = cache.last_refresh_at() if cache else None
    last_human = (
        last.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last else None
    )
    return templates.TemplateResponse(
        request=request, name="online.html",
        context={
            "page_name": "online", "projects": items,
            "last_refresh_at": last.isoformat() if last else None,
            "last_refresh_human": last_human, "errors": [],
        },
    )


@router.get("/settings", response_class=HTMLResponse)
async def settings_page(request: Request):
    """设置页面:网页端编辑在架监控等配置。"""
    app = request.app
    templates = app.state.templates
    # 从内存 store.cfg 拿当前值
    from src.scheduler.config import BroadcastConfig
    cfg = BroadcastConfig()
    store = getattr(app.state, "store", None)
    if store is not None and hasattr(store, "cfg"):
        cfg = store.cfg
    # 从 store 拿当前 payment_info(全局,key="*")
    payment_info = None
    if store is not None:
        try:
            payment_info = store.get_payment_info("*")
        except Exception:
            payment_info = None
    last = app.state.cache.last_refresh_at() if app.state.cache else None
    last_human = (
        last.astimezone(bot_templates.DISPLAY_TZ).strftime("%Y-%m-%d %H:%M:%S")
        if last else None
    )
    return templates.TemplateResponse(
        request=request, name="settings.html",
        context={
            "page_name": "settings",
            "config": {
                "online_check_interval_hours": cfg.online_check_interval_hours,
                "online_check_max_attempts": cfg.online_check_max_attempts,
                "online_check_retry_interval_minutes": cfg.online_check_retry_interval_minutes,
                "online_check_proxy_api_url": cfg.online_check_proxy_api_url,
                "online_check_default_country": cfg.online_check_default_country,
            },
            "payment_info": payment_info,
            "last_refresh_at": last.isoformat() if last else None,
            "last_refresh_human": last_human, "errors": [],
        },
    )
