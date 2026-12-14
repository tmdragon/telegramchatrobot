"""JSON API 路由。"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import unquote
from uuid import uuid4

from fastapi import APIRouter, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from src.models.project import Mapping as MappingModel
from src.models.status import normalize as normalize_status
from src.sheets.parser import HASH_CANDIDATES
from src.sheets.repo import WriteVerificationError
from src.web.artifact_links import describe_expiry
from src.web.cache import LOCKED_RECOGNIZED_AS, SECRET_RECOGNIZED_AS
from src.web.filters import STATUS_DISPLAY
from src.web.mapping_cache import load_mappings, refresh_mappings
from src.web.rename import RenameConflict, RenameError, rename_project
from src.web.vps_info import describe_access

log = logging.getLogger(__name__)

_CHAT_ID_RE = re.compile(r"^-?\d+$")

router = APIRouter(prefix="/api")


def _status_label(status) -> str:
    """状态显示名 —— 与 Jinja 的 ``status_badge`` 过滤器同一套映射。

    总览页动态新增 / 更新的行必须和服务端渲染出来的行长得一样（中文名、同一套 modifier），
    所以显示名由服务端给，前端不再自己拼英文原码。
    """
    if status is not None and status in STATUS_DISPLAY:
        return STATUS_DISPLAY[status][1]
    return status.value if status is not None else "未知"


def _status_modifier(status) -> str:
    """徽章 modifier（``status-badge--xxx``），未知状态走 unknown，与过滤器一致。"""
    if status is not None and status in STATUS_DISPLAY:
        return STATUS_DISPLAY[status][0]
    return "unknown"


class RefreshBody(BaseModel):
    spreadsheet_names: Optional[list[str]] = None


class FieldEditBody(BaseModel):
    new_value: str


class RenameProjectBody(BaseModel):
    new_project_id: str


class NewMappingBody(BaseModel):
    chat_id: int
    note: str = ""


class NewProjectBody(BaseModel):
    project_id: str
    project_name: str = ""
    package_name: str = ""
    launch_region: str = ""
    store_url: str = ""  # GP 默认填充的商店 URL(或用户手填)
    # === WW 项目基础字段(总是出现在表单)===
    a_package: str = ""        # 包版本名
    open_service_url: str = "" # 开关服地址(激活 URL,不是商店 URL)
    adjust_key: str = ""       # 广告/统计 key
    b_entry_name: str = ""     # B 入口名称
    # === info 字段(/info 命令会读取,master 表里有对应列才会被写入)===
    class_name: str = ""
    privacy_policy: str = ""
    sha1: str = ""
    sha256: str = ""
    hash_value: str = ""
    # === 对账字段(可选:如果有 reconciliation sheet 且传了 amount 就写对账表)===
    amount: Optional[float] = None
    mapping: Optional[NewMappingBody] = None


def _unique_groups(mappings: list) -> list[dict]:
    """从 mapping 列表中按 chat_id 去重,只保留 enabled=True 的群。

    返回按 chat_id 排序的 [{chat_id, note}, ...] 列表。
    用于"新增项目"表单的群下拉选择。
    """
    seen: dict[str, str] = {}  # chat_id -> note
    for m in mappings:
        if not m.enabled:
            continue
        if m.chat_id in seen:
            continue  # 重复 chat_id 跳过(保留第一次见到的 note)
        seen[m.chat_id] = m.note or ""
    return [
        {"chat_id": cid, "note": note}
        for cid, note in sorted(seen.items(), key=lambda kv: int(kv[0]))
    ]


@router.get("/projects")
async def get_projects(request: Request, include_deleted: bool = False):
    app = request.app
    cache = app.state.cache

    if cache is None or (cache.empty() and _store_empty(app)):
        raise HTTPException(
            status_code=503,
            detail="cold start failure: cache empty and no SQLite snapshot",
        )

    # 默认不含已删除项目；总览勾选「显示已删除」时前端带 include_deleted=1。
    summaries = cache.list_summaries(include_deleted=include_deleted) if cache else []
    last = cache.last_refresh_at() if cache else None
    # 「机器」列：整表批量取一次，不逐行查；只有编号/链接/有没有密码，**没有密码明文**。
    from src.web.vps_project_machines import project_machine_map
    project_machines = project_machine_map(getattr(app.state, "vps_machine_store", None))
    return {
        "last_refresh_at": last.isoformat() if last else None,
        "projects": [
            {
                "project_id": s.project_id,
                "project_name": s.project_name,
                "package_name": s.package_name,
                "status": s.status.value if s.status else None,
                # 显示名与 modifier 一起给前端：动态新增的行和服务端渲染的行完全一致。
                "status_label": _status_label(s.status),
                "status_modifier": _status_modifier(s.status),
                "dwell_seconds": s.dwell_seconds,
                "payment_status": s.payment_status.value if s.payment_status else None,
                "store_url": s.store_url,
                "last_store_check_result": s.last_store_check_result,
                "next_store_check_at": s.next_store_check_at.isoformat() if s.next_store_check_at else None,
                "published_at": s.published_at.isoformat() if s.published_at else None,
                # 未分配机器 = null；已分配只给编号/链接/有没有密码。
                "machine": project_machines.get(s.project_id),
                "deleted": s.deleted,
            }
            for s in summaries
        ],
        "error_count": cache.error_count() if cache else 0,
    }


# ---------- 项目软删除 / 恢复 ----------
# 只在库里打标记：Google 表格里的行不动，映射 / 提审任务 / 播报记录 / hash 缓存全部保留。
# 删除与恢复都不发任何 Telegram 消息、不触发状态变更播报；只写审计。


class DeleteProjectBody(BaseModel):
    confirm_project_id: str


def _audit_actor(request: Request) -> tuple[str, str | None]:
    """审计里的操作人：有 review 会话就用会话身份，否则记 web（总览页本身没有登录）。"""
    try:
        from src.web.review_auth import SESSION_COOKIE, resolve_session

        session = resolve_session(
            request.app.state.store, request.cookies.get(SESSION_COOKIE)
        )
        if session is not None:
            return session.actor, session.session_id[:8]
    except Exception:  # noqa: BLE001 —— 审计不能因为取身份失败而丢
        pass
    return "web", None


def _delete_warnings(request: Request, project_id: str) -> dict:
    """删除前的额外提示（**只提示，不禁止**）：有在跑的提审任务 / 已绑机器。"""
    store = request.app.state.store
    in_flight: list[dict] = []
    try:
        from src.models.review import REVIEW_TASK_IN_FLIGHT_STATUSES

        in_flight = [
            {"task_id": t.task_id, "status": t.status}
            for t in store.list_review_tasks(project_id)
            if t.status in REVIEW_TASK_IN_FLIGHT_STATUSES
        ]
    except Exception:  # noqa: BLE001
        in_flight = []
    machines: list[str] = []
    machine_store = getattr(request.app.state, "vps_machine_store", None)
    if machine_store is not None:
        try:
            machines = [m["machine_id"] for m in machine_store.machines_of_project(project_id)]
        except Exception:  # noqa: BLE001
            machines = []
    return {"in_flight_tasks": in_flight, "bound_machines": machines}


@router.get("/projects/{project_id}/delete-info")
async def get_project_delete_info(request: Request, project_id: str):
    """删除确认框要用的信息：有没有在跑的任务 / 有没有绑机器（只提示，不拦）。"""
    cache = request.app.state.cache
    project = cache.get(project_id, include_deleted=True) if cache else None
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    info = _delete_warnings(request, project_id)
    info.update({
        "project_id": project_id,
        "project_name": project.project_name or "",
        "already_deleted": cache.is_deleted(project_id),
    })
    return info


@router.post("/projects/{project_id}/delete")
async def delete_project(request: Request, project_id: str, body: DeleteProjectBody):
    """软删除：必须输入完整项目编号二次确认；有任务 / 有机器只提示，不拦。"""
    app = request.app
    cache = app.state.cache
    store = app.state.store
    if cache is None:
        raise HTTPException(status_code=503, detail="cache not initialized")
    project = cache.get(project_id, include_deleted=True)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    if cache.is_deleted(project_id):
        raise HTTPException(status_code=409, detail="项目已经是已删除状态")
    if (body.confirm_project_id or "").strip() != project_id:
        raise HTTPException(
            status_code=400, detail="输入的项目编号与要删除的项目不一致，没有删除",
        )

    warnings = _delete_warnings(request, project_id)

    # 已绑的机器自动解绑 —— 走机器表现有的解绑逻辑，不另写一套。
    unbound: list[str] = []
    machine_store = getattr(app.state, "vps_machine_store", None)
    if machine_store is not None:
        for machine in machine_store.machines_of_project(project_id):
            machine_store.unbind(machine["machine_id"], project_id)
            unbound.append(machine["machine_id"])

    now = datetime.now(timezone.utc)
    actor, actor_id = _audit_actor(request)
    store.mark_project_deleted(project_id, now, actor, "overview")
    cache.mark_deleted(project_id)
    # 审计先落库：标记和解绑已经生效，不能因为后面任何一步出错而丢掉「谁删的」记录。
    from src.models.review import ReviewAudit

    store.append_review_audit(ReviewAudit(
        str(uuid4()), f"project:{project_id}", actor, "project_deleted", now,
        actor_id=actor_id, after="source=overview",
    ))
    # 待播队列里压着的变化直接丢掉（已删除项目不播报）。尽力而为：清不掉也只影响
    # 「已删除项目还会不会播」，播报侧本身还会再拦一次已删除项目。
    refresher = getattr(app.state, "refresher", None)
    queue = getattr(refresher, "pending_changes", None) if refresher is not None else None
    if queue is not None:
        try:
            queue.ack(project_id)
        except Exception:  # noqa: BLE001
            pass
    return {
        "ok": True,
        "project_id": project_id,
        "unbound_machines": unbound,
        "warnings": warnings,
    }


@router.post("/projects/{project_id}/restore")
async def restore_project(request: Request, project_id: str):
    """恢复：摘掉已删除标记。机器不会自动绑回去（删除时已解绑），需要重新分配。"""
    app = request.app
    cache = app.state.cache
    store = app.state.store
    if cache is None:
        raise HTTPException(status_code=503, detail="cache not initialized")
    project = cache.get(project_id, include_deleted=True)
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    if not cache.is_deleted(project_id):
        raise HTTPException(status_code=409, detail="项目没有被删除")

    now = datetime.now(timezone.utc)
    actor, actor_id = _audit_actor(request)
    store.unmark_project_deleted(project_id)
    cache.unmark_deleted(project_id)
    from src.models.review import ReviewAudit

    store.append_review_audit(ReviewAudit(
        str(uuid4()), f"project:{project_id}", actor, "project_restored", now,
        actor_id=actor_id, after="source=overview",
    ))
    return {"ok": True, "project_id": project_id}


@router.get("/projects/new-form-fields")
async def get_new_form_fields(request: Request):
    """返回 master sheet 中实际存在的 info 字段(主activity类名/SHA-1/SHA-256/隐私政策/hash值)。

    给"新增项目"前端表单用,根据 master 表头动态渲染可选的 info 输入框。
    字段不存在就不出现在表单里,避免让用户填了一个 sheet 里没地方写的值。

    注意:必须注册在 GET /projects/{project_id} 之前,否则会被路径参数吞掉。
    """
    app = request.app
    cfg = app.state.cfg
    sheet_repo = app.state.sheet_repo
    master = next((s for s in cfg.spreadsheets if s.role == "master"), None)
    if master is None:
        raise HTTPException(status_code=500, detail="no master spreadsheet configured")
    try:
        fields = await asyncio.to_thread(
            sheet_repo.get_info_field_columns, master
        )
    except Exception as e:  # noqa: BLE001
        log.exception("get_info_field_columns failed for master sheet")
        raise HTTPException(status_code=502, detail=f"sheet header read failed: {e}")
    return {"info_fields": fields}


@router.post("/broadcast/all")
async def post_broadcast_all(request: Request):
    """一键广播所有客户群(每个项目的当前状态 → 该项目的群)。

    - skip_if_no_change=False:强制重发,不论状态是否变化
    - 走 broadcast_svc.broadcast_all 完整逻辑(渲染/发送/重试/store 记录)
    - 503 当 broadcast_svc 未配置;502 当 gspread / telegram 出错
    """
    app = request.app
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    if broadcast_svc is None:
        raise HTTPException(status_code=503, detail="broadcast service not configured")
    try:
        result = await broadcast_svc.broadcast_all(
            skip_if_no_change=False, dryrun=False,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("broadcast_all failed")
        raise HTTPException(status_code=502, detail=f"broadcast failed: {e}")
    return result


class BroadcastCustomBody(BaseModel):
    content: str
    chat_ids: Optional[list[str]] = None  # 可选:限制发送目标


@router.post("/broadcast/custom")
async def post_broadcast_custom(request: Request, body: BroadcastCustomBody):
    """发送自定义内容到所有启用的客户群(节日祝福/运营公告)。

    body:
      content: 要发送的文本(必填,自动 strip)
      chat_ids: 可选,只发给这些 chat_ids(默认所有 enabled mappings)

    503 当 broadcast_svc 未配置;502 当发送过程出错。
    """
    app = request.app
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    if broadcast_svc is None:
        raise HTTPException(status_code=503, detail="broadcast service not configured")
    content = (body.content or "").strip()
    if not content:
        raise HTTPException(status_code=400, detail="content 不能为空")
    try:
        result = await broadcast_svc.broadcast_custom_to_all_groups(
            content, chat_ids=body.chat_ids,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("broadcast_custom failed")
        raise HTTPException(status_code=502, detail=f"broadcast failed: {e}")
    return result


@router.get("/online/projects")
async def get_online_projects():
    """列出所有 PUBLISHED 项目 + 在线监控状态(给 /online 页用)。"""
    from src.models.status import StatusCode
    app = request.app
    cache = getattr(app.state, "cache", None)
    if cache is None:
        raise HTTPException(status_code=503, detail="cache not initialized")
    items = []
    for p in cache.list_projects():
        if p.status is None or p.status.value != "PUBLISHED":
            continue
        items.append({
            "project_id": p.project_id,
            "project_name": p.project_name or "",
            "store_url": p.store_url or "",
            "check_mode": p.check_mode,
            "proxy_country": p.proxy_country,
            "last_online_check_at": p.last_online_check_at.isoformat() if p.last_online_check_at else None,
            "last_online_check_result": p.last_online_check_result,
            "offline_pending_since": p.offline_pending_since.isoformat() if p.offline_pending_since else None,
            "offline_pending_attempts": p.offline_pending_attempts,
            "published_at": p.published_at.isoformat() if p.published_at else None,
        })
    return {"projects": items}


@router.get("/payment")
async def get_payment(request: Request):
    """返回全局结算信息(钱包统一,只此一条)。"""
    store = getattr(request.app.state, "store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="store not configured")
    GLOBAL_KEY = "*"
    try:
        info = await asyncio.to_thread(store.get_payment_info, GLOBAL_KEY)
    except Exception as e:  # noqa: BLE001
        log.exception("get_payment_info failed")
        raise HTTPException(status_code=502, detail=f"store read failed: {e}")
    if info is None:
        return {"configured": False}
    return {"configured": True, **info}


@router.put("/payment")
async def put_payment(
    request: Request,
    qr: UploadFile = File(...),
    wallet_address: str = Form(...),
):
    """上传 QR + 设置钱包地址(全局单条)。文件先传到 bot 存储 chat,拿 file_id 存 DB。

    multipart/form-data: qr=图片文件, wallet_address=文本
    """
    store = getattr(request.app.state, "store", None)
    bot_service = getattr(request.app.state, "bot_service", None)
    admin_chat_id = getattr(request.app.state, "admin_chat_id", None)
    if store is None or bot_service is None or admin_chat_id is None:
        raise HTTPException(status_code=503, detail="bot / store not configured")

    try:
        file_bytes = await qr.read()
        if not file_bytes:
            raise HTTPException(status_code=400, detail="qr 文件为空")
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("read qr file failed")
        raise HTTPException(status_code=500, detail=f"file read failed: {e}")

    try:
        file_id = await bot_service.upload_photo_to_storage(
            file_bytes=file_bytes,
            storage_chat_id=admin_chat_id,
            caption="global payment info (QR + wallet)",
        )
    except Exception as e:  # noqa: BLE001
        log.exception("upload_photo_to_storage failed")
        # Telegram Forbidden:bot can't initiate conversation with a user
        # 意思是 admin 没在私聊里给 bot 发过 /start,bot 不能主动发消息
        err_detail = str(e)
        if "Forbidden" in err_detail or "can't initiate" in err_detail:
            raise HTTPException(
                status_code=400,
                detail="bot 不能主动给 admin 发消息。请先在 Telegram 私聊 bot 发一次 /start 激活 DM 权限,再试。",
            )
        raise HTTPException(status_code=502, detail=f"telegram upload failed: {e}")

    GLOBAL_KEY = "*"
    try:
        await asyncio.to_thread(
            store.save_payment_info, GLOBAL_KEY, file_id, wallet_address.strip(),
        )
    except Exception as e:  # noqa: BLE001
        log.exception("save_payment_info failed")
        raise HTTPException(status_code=500, detail=f"db save failed: {e}")
    return {"qr_file_id": file_id, "wallet_address": wallet_address}


@router.delete("/payment")
async def delete_payment(request: Request):
    """清空全局结算信息(不删 Telegram 上的图片,只是不再引用)。"""
    store = getattr(request.app.state, "store", None)
    if store is None:
        raise HTTPException(status_code=503, detail="store not configured")
    GLOBAL_KEY = "*"
    try:
        await asyncio.to_thread(store.delete_payment_info, GLOBAL_KEY)
    except Exception as e:  # noqa: BLE001
        log.exception("delete_payment_info failed")
        raise HTTPException(status_code=502, detail=f"db delete failed: {e}")
    return {"deleted": True}


@router.post("/online/projects/{project_id}/recheck")
async def post_online_recheck(project_id: str):
    """手动触发单个项目的在架检查(忽略时间间隔,立刻查)。"""
    app = request.app
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    cfg = getattr(app.state, "broadcast_cfg", None)
    refresher = getattr(app.state, "refresher", None)
    if broadcast_svc is None or cfg is None or refresher is None:
        raise HTTPException(status_code=503, detail="online monitor not configured")
    try:
        from src.scheduler.jobs import _online_check_one
        proj = refresher.cache.get(project_id) if refresher.cache else None
        if proj is None:
            raise HTTPException(status_code=404, detail=f"project {project_id} not found")
        r = await _online_check_one(proj, broadcast_svc, cfg, refresher)
        return r
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("manual online recheck failed (project=%s)", project_id)
        raise HTTPException(status_code=500, detail=f"recheck failed: {e}")


@router.get("/projects/{project_id}/hash")
async def get_project_hash(request: Request, project_id: str):
    """读项目在 gp-packer-server 上的 hash 缓存(无缓存返回 200 + null)。"""
    store = request.app.state.store
    row = store.get_gp_packer_hash(project_id)
    if row is None:
        return {"project_id": project_id, "cached": False}
    return {"project_id": project_id, "cached": True, **row}


@router.post("/projects/{project_id}/refresh-hash")
async def post_refresh_hash(request: Request, project_id: str):
    """从 gp-packer-server 取 hash 并缓存。project_id 大小写不敏感。

    503 = gp-packer 未配置
    404 = 项目不在 server 上(也可能是 token 没 grant)
    502 = 网络/认证/限流
    """
    app = request.app
    client = getattr(app.state, "gp_packer_client", None)
    store = getattr(app.state, "store", None)
    if client is None:
        raise HTTPException(status_code=503, detail="gp-packer-server not configured")
    if store is None:
        raise HTTPException(status_code=503, detail="store not configured")

    try:
        canonical = await client.resolve_canonical_appid(project_id)
        if canonical is None:
            # 缓存"未找到"状态,UI 显示 "项目不在 server"
            # 文案带上试过的 key(完整名 + 括号前基础名),便于定位括号后缀问题
            from src.gp_packer import appid_candidates
            detail = "appid not found on server (tried: {})".format(
                ", ".join(appid_candidates(project_id))
            )
            store.upsert_gp_packer_hash(project_id, last_error=detail)
            raise HTTPException(status_code=404, detail=detail)
        info = await client.get_info(canonical)
        # user 期望的"hash"是 properties 文本里的 keyhash 字段(base64),不是 jks_sha256
        from src.gp_packer import parse_properties
        props = parse_properties(info.get("properties", ""))
        hash_key = props.get("keyhash") or props.get("hashKey")  # keyhash 优先,旧字段名兜底
        sha = info.get("jks_sha256")
        main_act = info.get("main_activity")
        store.upsert_gp_packer_hash(
            project_id,
            appid_canonical=canonical,
            jks_sha256=sha,
            jks_size=info.get("jks_size"),
            main_activity=main_act,
            hash_key=hash_key,
        )

        # 把 hash / main_activity 回写到 sheet 的对应列(让 /info 命令也能读到)
        # + 同时更新 cache in-place,避免 /info 还要等下一次 background refresh
        cache = getattr(app.state, "cache", None)
        proj = cache.get(project_id) if cache else None
        if proj and (hash_key or main_act):
            for sv in proj.sheets:
                for f in sv.fields:
                    if f.recognized_as == "hash_value" and hash_key:
                        f.value = hash_key
                    elif f.recognized_as == "class_name" and main_act:
                        f.value = main_act
            # 写回 sheet(下次 refresh 自然会看到;失败不影响 SQLite 缓存)
            refresher = getattr(app.state, "refresher", None)
            if refresher is not None:
                import asyncio
                for recognized_as, new_val in (("hash_value", hash_key), ("class_name", main_act)):
                    if not new_val:
                        continue
                    field = next(
                        (f for sv in proj.sheets for f in sv.fields if f.recognized_as == recognized_as),
                        None,
                    )
                    if field is None:
                        continue
                    try:
                        await asyncio.to_thread(
                            refresher.sheet_repo.update_cell_by_header,
                            spreadsheet_id=refresher.cfg.spreadsheets[0].id,
                            worksheet_name=refresher.cfg.spreadsheets[0].name,
                            row=field.row_index,
                            header_name=field.name,
                            new_value=new_val,
                        )
                    except Exception:  # noqa: BLE001
                        log.exception(
                            "gp_packer: failed to write %s back to sheet for %s (cache 已更新)",
                            recognized_as, project_id,
                        )

        return {
            "project_id": project_id,
            "appid_canonical": canonical,
            "hash_key": hash_key,
            "jks_sha256": sha,
            "jks_size": info.get("jks_size"),
            "main_activity": main_act,
        }
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        # 4xx/5xx 之外的错误(包括 gp_packer 各种异常)→ 缓存 last_error
        from src.gp_packer import (
            GpPackerAuthError,
            GpPackerError,
            GpPackerNotFound,
            GpPackerRateLimited,
        )
        if isinstance(e, GpPackerNotFound):
            store.upsert_gp_packer_hash(project_id, last_error="not found")
            raise HTTPException(status_code=404, detail="appid not found on server")
        if isinstance(e, GpPackerAuthError):
            store.upsert_gp_packer_hash(project_id, last_error=f"auth: {e.detail or e}")
            raise HTTPException(status_code=502, detail=f"gp-packer auth error: {e.detail or e}")
        if isinstance(e, GpPackerRateLimited):
            store.upsert_gp_packer_hash(project_id, last_error="rate limited")
            raise HTTPException(status_code=429, detail="gp-packer rate limit exceeded")
        if isinstance(e, GpPackerError):
            store.upsert_gp_packer_hash(project_id, last_error=str(e))
            raise HTTPException(status_code=502, detail=f"gp-packer error: {e}")
        # 未知错误(应该是不会到这里)
        log.exception("unexpected error in refresh-hash (project=%s)", project_id)
        store.upsert_gp_packer_hash(project_id, last_error=f"unexpected: {e}")
        raise HTTPException(status_code=500, detail=f"refresh-hash failed: {e}")


_ARTIFACT_TYPES = ("aab", "apk")


@router.post("/projects/{project_id}/artifact-link")
async def post_artifact_link(
    request: Request,
    project_id: str,
    artifact_type: str = Query(default="aab", alias="type"),
):
    """向 gp-packer-server 要一条产物公开下载链接。**不落库、不写表格。**

    链接由 gp-packer 的 public-link 现场签发：不过期、跨重建稳定（签名只覆盖 appid 与
    文件类型），所以既不需要缓存，也不需要"过期后重新获取"。自动化跑之前调同一个接口
    即可，顺便拿到 filename / size / sha256 供下载后校验。

    链接本身是凭据（持有即可无 token 下载），所以只放进响应体，绝不写日志、写表或写库。

    错误：
    - 400  type 不是 apk/aab
    - 503  gp-packer 未配置
    - 403  token 没有覆盖该 appid 的 files 授权（public-link 要 files grant，不是 keys）
    - 404  该 appid 没有这个类型的构建
    - 429  gp-packer 限流（60 次/分钟，按 token 计）
    - 502  token 无效/已吊销/已过期，或其它 gp-packer 错误
    """
    client = getattr(request.app.state, "gp_packer_client", None)
    if client is None:
        raise HTTPException(status_code=503, detail="gp-packer-server not configured")

    kind = (artifact_type or "").strip().lower()
    if kind not in _ARTIFACT_TYPES:
        raise HTTPException(status_code=400, detail="type must be aab or apk")

    try:
        link = await client.get_public_link(project_id, type_=kind)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        from src.gp_packer import (
            GpPackerAuthError,
            GpPackerError,
            GpPackerNotFound,
            GpPackerRateLimited,
        )

        if isinstance(e, GpPackerNotFound):
            raise HTTPException(
                status_code=404,
                detail=f"gp-packer 上没有该 appid 的 {kind} 构建：{e.detail or e}",
            )
        if isinstance(e, GpPackerAuthError):
            if e.status == 403:
                raise HTTPException(
                    status_code=403,
                    detail="gp-packer token 没有覆盖该 appid 的 files 授权"
                           "（public-link 需要 files grant，不是 keys）",
                )
            raise HTTPException(status_code=502, detail=f"gp-packer token 不可用：{e.detail or e}")
        if isinstance(e, GpPackerRateLimited):
            raise HTTPException(status_code=429, detail="gp-packer rate limit exceeded")
        if isinstance(e, GpPackerError):
            raise HTTPException(status_code=502, detail=f"gp-packer error: {e}")
        log.exception("unexpected error in artifact-link (project=%s)", project_id)
        raise HTTPException(status_code=500, detail="artifact-link failed")

    return {"project_id": project_id, **link}


@router.get("/statuses")
async def get_statuses():
    """返回所有合法状态选项(用于项目详情页"状态"列的内联编辑下拉框)。

    每条 {code, display, aliases}:
    - code: StatusCode 枚举值(如 ORDERED)
    - display: 中文显示名(来自 STATUS_DISPLAY_CN)
    - aliases: 所有合法中文/英文别名(用户填到 sheet 的字符串,
      由 normalize_status 识别为该 code)

    前端每个状态只渲染一个选项(display),aliases 仅用于识别"当前 cell
    的原文属于哪个状态",不让别名把下拉框撑成几十行。
    """
    from src.models.status import StatusCode, ALIASES
    from src.bot.templates import STATUS_DISPLAY_CN
    return {
        "statuses": [
            {
                "code": code.value,
                "display": STATUS_DISPLAY_CN.get(code, code.value),
                "aliases": list(ALIASES.get(code, [])),
            }
            for code in StatusCode
        ]
    }


@router.post("/refresh")
async def post_refresh(request: Request, body: Optional[RefreshBody] = None):
    app = request.app
    refresher = getattr(app.state, "refresher", None)
    if refresher is None:
        raise HTTPException(status_code=503, detail="refresher not initialized")
    broadcast_svc = getattr(app.state, "broadcast_svc", None)

    result = await refresher.refresh_now(
        spreadsheet_names=(body.spreadsheet_names if body else None),
    )

    # 手动刷新也算事件驱动：检测到状态变化 → 立即播报该变化的项目
    # 与 _refresh_and_broadcast_wrapper 行为对齐（auto refresh 也会播）。
    #
    # 走 refresher 的待播队列而不是本次的 changes：本次 refresh 可能只是
    # 消费掉了上一轮遗留的变化，真正的待播变化在队列里。
    broadcast_count = 0
    if broadcast_svc is not None:
        pending = await broadcast_svc.broadcast_pending_changes(refresher)
        broadcast_count = pending.get("sent", 0)

    result["broadcast_count"] = broadcast_count
    return result


def _store_empty(app) -> bool:
    """检查 Store 是否所有 spreadsheet 都无快照。"""
    store = app.state.store
    cfg = app.state.cfg
    for ss in cfg.spreadsheets:
        if store.load_latest_snapshot(ss.id, ss.name) is not None:
            return False
    return True


@router.get("/projects/{project_id}")
async def get_project_detail(request: Request, project_id: str):
    app = request.app
    cache = app.state.cache
    if cache is None:
        raise HTTPException(status_code=503, detail="cache not initialized")
    p = cache.get(project_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")

    from src.web.cache import LOCKED_RECOGNIZED_AS, SECRET_RECOGNIZED_AS

    def field_payload(field, sheet_view):
        # field_id 格式: {spreadsheet_id}::{sheet_name}::{row}::{col}
        # 第一段必须是 spreadsheet_id(给 gspread open_by_key 用),
        # 不是 sheet_name(那是 tab 名,会 404)
        fid = f"{sheet_view.spreadsheet_id}::{sheet_view.sheet_name}::{field.row_index}::{field.column_index}"
        editable = (field.recognized_as or "") not in LOCKED_RECOGNIZED_AS
        # vps_info 装的是远程访问凭据：只回"是否已配置"，绝不回原值。
        is_secret = field.recognized_as in SECRET_RECOGNIZED_AS
        if is_secret:
            value = "已配置" if str(field.value or "").strip() else "未配置"
        else:
            value = field.value
        return {
            "field_id": fid,
            "name": field.name,
            "value": value,
            "recognized_as": field.recognized_as,
            "editable": editable,
            "secret": is_secret,
        }

    last = cache.last_refresh_at()
    return {
        "project": {
            "project_id": p.project_id,
            "project_name": p.project_name,
            "status": p.status.value if p.status else None,
            "status_changed_at": p.status_changed_at.isoformat() if p.status_changed_at else None,
            "status_history": [
                {"status": s.value if hasattr(s, "value") else s, "at": t.isoformat()}
                for s, t in p.status_history
            ],
            "sheets": [
                {
                    "spreadsheet_id": sv.spreadsheet_id,
                    "spreadsheet_name": sv.sheet_name,
                    "sheet_name": sv.sheet_name,
                    "fetched_at": sv.fetched_at.isoformat(),
                    "fields": [field_payload(f, sv) for f in sv.fields],
                }
                for sv in p.sheets
            ],
        },
        "last_refresh_at": last.isoformat() if last else None,
    }


@router.post("/projects/{project_id}/check-store")
async def post_check_store(request: Request, project_id: str):
    """手动触发单个项目的商店上架检查（忽略时间间隔，立刻查）。"""
    app = request.app
    refresher = getattr(app.state, "refresher", None)
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    scheduler_cfg = getattr(app.state, "scheduler_cfg", None)
    if refresher is None or broadcast_svc is None or scheduler_cfg is None:
        raise HTTPException(status_code=503, detail="store monitor not initialized")
    from src.scheduler.jobs import trigger_store_check_now
    result = await trigger_store_check_now(
        refresher, broadcast_svc, scheduler_cfg, project_id
    )
    if not result.get("ok"):
        reason = result.get("reason", "unknown")
        status = 404 if reason == "not_found" else 400
        raise HTTPException(status_code=status, detail=reason)
    return result


def _decode_field_id(field_id: str) -> tuple[str, str, int, int]:
    """field_id → (spreadsheet_name, sheet_name, row, col)；格式不对抛 400。"""
    try:
        decoded = unquote(field_id)
        parts = decoded.split("::", 3)
        if len(parts) != 4:
            raise ValueError("invalid field_id segments")
        spreadsheet_name, sheet_name, row_s, col_s = parts
        return spreadsheet_name, sheet_name, int(row_s), int(col_s)
    except Exception:
        raise HTTPException(status_code=400, detail="invalid field_id encoding")


def _locate_field(project, sheet_name: str, row: int, col: int):
    for sv in project.sheets:
        if sv.sheet_name != sheet_name:
            continue
        for f in sv.fields:
            if f.row_index == row and f.column_index == col:
                return f
    return None


def _mask_if_secret(field, value):
    """敏感字段一律只回"是否已配置"，写入路径的响应也一样。"""
    if field is not None and field.recognized_as in SECRET_RECOGNIZED_AS:
        return "已配置" if str(value or "").strip() else "未配置"
    return value


@router.get("/projects/{project_id}/fields/{field_id}/raw")
async def get_field_raw(request: Request, project_id: str, field_id: str):
    """按需返回敏感字段的原值。默认屏蔽，只有页面点了"显示/编辑"才调这个接口。

    2026-12-08 收紧：这个接口过去没有应用层鉴权，任何能过 nginx Basic Auth 的人都能读到
    整格凭据（分享链接里的 key + 访问密码）。现在要求提审工作台那套身份
    （会话 cookie 或 `X-Review-API-Key`），并把每次读取写进审计。
    """
    from src.web.review_auth import SESSION_COOKIE, authenticate

    identity = authenticate(
        request.app.state.store,
        getattr(request.app.state, "review_api_key", ""),
        request.headers.get("x-review-api-key"),
        request.cookies.get(SESSION_COOKIE),
    )
    if identity is None:
        raise HTTPException(status_code=401, detail="review API authentication required")
    actor, actor_id = identity
    app = request.app
    cache = app.state.cache
    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache empty")
    p = cache.get(project_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    _, sheet_name, row, col = _decode_field_id(field_id)
    field = _locate_field(p, sheet_name, row, col)
    if field is None:
        raise HTTPException(status_code=404, detail="field not in current snapshot")
    if field.recognized_as not in SECRET_RECOGNIZED_AS:
        raise HTTPException(status_code=400, detail="field is not a secret field")
    from datetime import datetime, timezone
    from uuid import uuid4

    from src.models.review import ReviewAudit

    app.state.store.append_review_audit(
        ReviewAudit(
            str(uuid4()), f"field:{project_id}", actor, "secret_field_revealed",
            datetime.now(timezone.utc), actor_id=actor_id, after=field.recognized_as or "",
        )
    )
    return {"field_id": field_id, "name": field.name, "value": field.value}


@router.get("/projects/{project_id}/fields/{field_id}/expiry")
async def get_field_expiry(request: Request, project_id: str, field_id: str):
    """产物下载链接的有效期徽章数据。

    内联编辑会把新链接写回表格，页面上的徽章必须跟着重算；判定逻辑只在服务端一份
    （src/web/artifact_links.py），JS 不重复实现，避免两套阈值/文案各说各话。
    响应只含状态、文案与过期时刻，不回显链接本身（链接带 sig）。
    """
    app = request.app
    cache = app.state.cache
    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache empty")
    p = cache.get(project_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    _, sheet_name, row, col = _decode_field_id(field_id)
    field = _locate_field(p, sheet_name, row, col)
    if field is None:
        raise HTTPException(status_code=404, detail="field not in current snapshot")
    if field.recognized_as != "artifact_url":
        raise HTTPException(status_code=400, detail="field is not an artifact url field")
    return describe_expiry(field.value)


@router.get("/projects/{project_id}/fields/{field_id}/vps-access")
async def get_field_vps_access(request: Request, project_id: str, field_id: str):
    """vps_info 分享链接的有效期徽章数据。

    内联编辑会换掉整格内容，页面上的徽章必须跟着重算；判定逻辑只在服务端一份
    （src/web/vps_info.py），JS 不重复实现。响应只含状态、文案与剩余秒数，
    **不回显单元格内容**（链接带 key，还有访问密码）。
    """
    app = request.app
    cache = app.state.cache
    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache empty")
    p = cache.get(project_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")
    _, sheet_name, row, col = _decode_field_id(field_id)
    field = _locate_field(p, sheet_name, row, col)
    if field is None:
        raise HTTPException(status_code=404, detail="field not in current snapshot")
    if field.recognized_as != "vps_info":
        raise HTTPException(status_code=400, detail="field is not a vps_info field")
    return describe_access(field.value)


def _is_hash_value_field(field) -> bool:
    """是不是「hash值」列 —— 自动回写（src/bot/hash_backfill.py）与手工补录写的是同一格。

    recognized_as 优先；冷启动从快照 hydrate 时这一列可能没有 recognized_as，
    再按表头名兜底（候选与 HeaderDetector 用的 HASH_CANDIDATES 同一份）。
    """
    if field is None:
        return False
    if (getattr(field, "recognized_as", None) or "") == "hash_value":
        return True
    return (getattr(field, "name", None) or "").strip() in HASH_CANDIDATES


def _audit_hash_manual_edit(
    request: Request, project_id: str, sheet_name: str, row: int, col: int,
    before: str, after: str,
) -> bool:
    """hash 值手工补录的审计：谁改的、改前改后（hash 不是密码，原样记）。

    表格已经写成功了，审计写失败不拦这次保存，只记日志并把 ``audit_written=False`` 带回去。
    """
    try:
        from src.models.review import ReviewAudit

        actor, actor_id = _audit_actor(request)
        request.app.state.store.append_review_audit(ReviewAudit(
            str(uuid4()), f"project:{project_id}", actor, "hash_manual_edit",
            datetime.now(timezone.utc), step_key=f"{sheet_name}!R{row}C{col}",
            actor_id=actor_id, before=before, after=after,
        ))
        return True
    except Exception:  # noqa: BLE001
        log.exception("hash 手工补录审计写入失败 (project=%s)", project_id)
        return False


@router.put("/projects/{project_id}/fields/{field_id}")
async def put_field(request: Request, project_id: str, field_id: str, body: FieldEditBody):
    """字段编辑流程：decode field_id → 校验 → asyncio.to_thread(update_cell) → 更新 cache。

    SheetRepo.update_cell 是同步阻塞 IO（gspread），必须 asyncio.to_thread 包到线程池，
    否则 uvicorn 单线程 loop 会被阻塞。
    """
    app = request.app
    cache = app.state.cache
    store = app.state.store
    sheet_repo = app.state.sheet_repo

    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache empty")

    p = cache.get(project_id)
    if p is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")

    spreadsheet_name, sheet_name, row, col = _decode_field_id(field_id)

    new_value = (body.new_value or "").strip()
    if not new_value:
        raise HTTPException(status_code=400, detail="new_value is empty")

    # 在当前快照中定位 field
    target_field = _locate_field(p, sheet_name, row, col)
    if target_field is None:
        raise HTTPException(status_code=404, detail="field not in current snapshot")

    # locked guard
    if (target_field.recognized_as or "") in LOCKED_RECOGNIZED_AS:
        raise HTTPException(
            status_code=400,
            detail=f"field '{target_field.name}' is locked (recognized_as={target_field.recognized_as})",
        )

    # 写 Sheets（异步包装同步 IO）
    original_value = target_field.value
    try:
        verified = await asyncio.to_thread(
            sheet_repo.update_cell, spreadsheet_name, sheet_name, row, col, new_value,
        )
    except WriteVerificationError as e:
        # 409 回滚：返回原值让 UI 还原（敏感字段只回屏蔽后的状态）
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(e),
                "original_value": _mask_if_secret(target_field, original_value),
                "field_id": field_id,
            },
        )
    except Exception as e:  # noqa: BLE001
        log.exception("transport error: gspread write failed (project=%s sheet=%s row=%s col=%s)",
                     project_id, sheet_name, row, col)
        raise HTTPException(status_code=502, detail=f"transport error: {e}")

    # 更新 cache
    cache.update_field_value(project_id, spreadsheet_name, sheet_name, row, col, verified)

    # 「hash值」列（手工补录 / 改错重填）单独记审计：谁改的、改前改后。
    # 这一列不是 status，下面的播报分支只在 recognized_as == "status" 时才进，
    # 所以手工保存不触发播报、不触发自动发投放信息、不动任何状态字段。
    audit_written = True
    if _is_hash_value_field(target_field):
        audit_written = _audit_hash_manual_edit(
            request, project_id, sheet_name, row, col, original_value, verified,
        )

    # 若改的是状态列，记录到 status_history
    status_changed = False
    new_status_code = None
    if target_field.recognized_as == "status":
        new_status_code = normalize_status(verified)
        if new_status_code is not None and new_status_code != p.status:
            now = datetime.now(timezone.utc)
            store.record_status(project_id, new_status_code.value, now)
            p.status = new_status_code
            # 同时更新 status_raw,否则 render_broadcast 用 status_display_text()
            # 优先返回 status_raw(原 sheet 文本),播报里会显示老的字符串
            p.status_raw = verified
            p.status_changed_at = now
            # 上线时间:状态变成 PUBLISHED 时记录(给管理界面展示)
            if new_status_code.value == "PUBLISHED":
                p.published_at = now
            status_changed = True

    # 状态变更 → 立即播报(跟 post_refresh 流程对齐;
    # 之前 PUT 不触发播报是因为 inline edit 一直 502 失败没人发现这个 gap)
    broadcast_triggered = False
    if status_changed:
        broadcast_svc = getattr(app.state, "broadcast_svc", None)
        refresher = getattr(app.state, "refresher", None)
        if refresher is not None:
            # 同步 refresher 的快照 + 进待播队列:
            # - 不同步的话下一次 refresh 会把这次变化又检测一遍 → 播两遍
            # - 进队列的话发送失败会留在队列里,下一轮重试,不会静默丢掉
            refresher.note_status_change(p)
        if broadcast_svc is not None:
            try:
                if refresher is not None:
                    await broadcast_svc.broadcast_pending_changes(refresher)
                else:
                    await broadcast_svc.broadcast_project(p)
                broadcast_triggered = True
            except Exception:  # noqa: BLE001
                log.exception("broadcast after field edit failed (project=%s)", project_id)

    return {
        "field_id": field_id,
        "value": _mask_if_secret(target_field, verified),
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "status_changed": status_changed,
        "new_status_code": new_status_code.value if new_status_code else None,
        "broadcast_triggered": broadcast_triggered,
        "audit_written": audit_written,
    }


@router.put("/projects/{project_id}/project-id")
async def put_project_id(request: Request, project_id: str, body: RenameProjectBody):
    """改项目编号：级联改项目表 + 对账表 + 映射表，并同步内存态。

    编号是全系统的身份主键，所以这是一次跨表写：
    - 写表没有事务，中途失败会把已写的格改回旧编号（回滚）
    - SQLite 里的历史记录不迁移，影响以 warnings 返回给用户

    错误：
    - 400 输入不合法（空/含空白/超长/与旧编号相同）
    - 404 项目不在 cache 里
    - 409 新编号已被占用
    - 502 写表失败（已回滚）
    """
    app = request.app
    cache = app.state.cache
    sheet_repo = app.state.sheet_repo
    mapping_repo = app.state.mapping_repo
    cfg = app.state.cfg
    refresher = getattr(app.state, "refresher", None)

    if cache is None or cache.empty():
        raise HTTPException(status_code=503, detail="cache empty")
    if cache.get(project_id) is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not found")

    try:
        result = await asyncio.to_thread(
            rename_project,
            project_id,
            body.new_project_id,
            cfg=cfg,
            sheet_repo=sheet_repo,
            mapping_repo=mapping_repo,
            cache=cache,
            refresher=refresher,
        )
    except RenameConflict as e:
        raise HTTPException(status_code=409, detail=str(e))
    except RenameError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
    except Exception as e:  # noqa: BLE001
        log.exception("rename failed (%s -> %s)", project_id, body.new_project_id)
        raise HTTPException(status_code=502, detail=f"rename failed: {e}")
    finally:
        # 改号会级联写映射表；失败时已尝试回滚但回滚可能不完全，
        # 所以无论成败都立刻回源换掉缓存——宁可保存慢一点，也不能让页面显示旧编号。
        await refresh_mappings(app)

    return {
        "ok": True,
        "old_project_id": result.old_project_id,
        "new_project_id": result.new_project_id,
        "updated": result.updated,
        "warnings": result.warnings,
    }


def _sheet_write_error(e: Exception) -> HTTPException:
    """把 Sheets 写异常翻译成用户看得懂的 HTTP 错误。

    429 = 写配额用尽（Google Sheets 每分钟 60 次写请求）。原来统一包成
    502 "sheet write failed: APIError: [429] ..." —— 用户看不出是配额问题，
    只以为系统坏了。
    """
    if getattr(e, "code", None) == 429:
        return HTTPException(
            status_code=429,
            detail="Google Sheets 写配额用尽（每分钟 60 次写请求）,请 1 分钟后再试",
        )
    return HTTPException(status_code=502, detail=f"sheet write failed: {e}")


@router.get("/mappings")
async def get_mappings(request: Request):
    """返回所有映射。同步 IO 走 asyncio.to_thread（缓存层内部已 to_thread）。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    try:
        items = await load_mappings(app, mapping_repo, "load_all")
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    return {
        "mappings": [
            {
                "project_id": m.project_id,
                "chat_id": m.chat_id,
                "note": m.note,
                "enabled": m.enabled,
                "last_broadcast_at": m.last_broadcast_at.isoformat() if m.last_broadcast_at else None,
                "last_broadcast_status": m.last_broadcast_status,
                "last_error": m.last_error,
            }
            for m in items
        ]
    }


class MappingCreateBody(BaseModel):
    project_id: str
    chat_id: str
    note: str = ""
    enabled: bool = True


class MappingUpdateBody(BaseModel):
    chat_id: str | None = None
    note: str | None = None
    enabled: bool | None = None


@router.post("/mappings", status_code=201)
async def post_mapping(request: Request, body: MappingCreateBody):
    app = request.app
    mapping_repo = app.state.mapping_repo
    store = app.state.store

    project_id = (body.project_id or "").strip()
    chat_id = (body.chat_id or "").strip()
    if not project_id:
        raise HTTPException(status_code=400, detail="project_id is required")
    if not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="chat_id must be signed integer (e.g. -100...)")

    # 查重
    try:
        existing = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    if any(m.project_id == project_id for m in existing):
        raise HTTPException(status_code=400, detail=f"mapping for {project_id} already exists (duplicate)")

    mapping = MappingModel(
        project_id=project_id, chat_id=chat_id, note=body.note, enabled=body.enabled,
        last_broadcast_at=None, last_broadcast_status=None, last_error=None,
    )
    try:
        await asyncio.to_thread(mapping_repo.upsert, mapping)
        await asyncio.to_thread(store.save_mapping_snapshot, mapping)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"write failed: {e}")
    await refresh_mappings(app)  # 写完立刻回源：下一次打开页面要看到这条新映射，且不用等
    return {
        "project_id": mapping.project_id,
        "chat_id": mapping.chat_id,
        "note": mapping.note,
        "enabled": mapping.enabled,
    }


@router.put("/mappings/{project_id}")
async def put_mapping(request: Request, project_id: str, body: MappingUpdateBody):
    app = request.app
    mapping_repo = app.state.mapping_repo
    store = app.state.store

    try:
        existing_list = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    existing = next((m for m in existing_list if m.project_id == project_id), None)
    if existing is None:
        raise HTTPException(status_code=404, detail=f"mapping {project_id} not found")

    updated = MappingModel(
        project_id=existing.project_id,
        chat_id=(body.chat_id if body.chat_id is not None else existing.chat_id),
        note=(body.note if body.note is not None else existing.note),
        enabled=(body.enabled if body.enabled is not None else existing.enabled),
        last_broadcast_at=existing.last_broadcast_at,  # 保留
        last_broadcast_status=existing.last_broadcast_status,
        last_error=existing.last_error,
    )
    if updated.chat_id and not _CHAT_ID_RE.match(updated.chat_id):
        raise HTTPException(status_code=400, detail="chat_id must be signed integer")
    try:
        await asyncio.to_thread(mapping_repo.upsert, updated)
        await asyncio.to_thread(store.save_mapping_snapshot, updated)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"write failed: {e}")
    await refresh_mappings(app)  # 写完立刻回源：下一次打开页面要看到改后的值，且不用等
    return {
        "project_id": updated.project_id,
        "chat_id": updated.chat_id,
        "note": updated.note,
        "enabled": updated.enabled,
        "last_broadcast_at": updated.last_broadcast_at.isoformat() if updated.last_broadcast_at else None,
    }


@router.delete("/mappings/{project_id}")
async def delete_mapping(request: Request, project_id: str):
    """软删除：Phase 1 MappingRepo.delete 设置 enabled=FALSE。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    store = app.state.store
    try:
        await asyncio.to_thread(mapping_repo.delete, project_id)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"delete failed: {e}")
    # 同步本地 SQLite 快照（保 enabled=FALSE）
    try:
        existing_list = await asyncio.to_thread(mapping_repo.load_all)
    except Exception:  # noqa: BLE001
        existing_list = []
    existing = next((m for m in existing_list if m.project_id == project_id), None)
    if existing is not None:
        await asyncio.to_thread(store.save_mapping_snapshot, existing)
    await refresh_mappings(app)  # 写完立刻回源：下一次打开页面要看到这条已停用，且不用等
    return {
        "project_id": project_id,
        "enabled": False,
        "deleted_at": datetime.now(timezone.utc).isoformat(),
    }


@router.post("/mappings/{project_id}/test-send")
async def post_test_send(request: Request, project_id: str):
    """立即渲染文案并发送给该项目的映射 chat（用于 UI "测试发送"按钮）。

    503 bot_service 未配置；404 mapping 不存在 / project 不在 cache；
    502 Telegram API 失败；200 成功。
    """
    app = request.app
    bot_service = app.state.bot_service
    if bot_service is None:
        raise HTTPException(status_code=503, detail="Telegram bot not configured")

    # 解析 mapping（同步 gspread → to_thread）
    mapping_repo = app.state.mapping_repo
    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    mapping = next((m for m in mappings if m.project_id == project_id), None)
    if mapping is None:
        raise HTTPException(status_code=404, detail=f"mapping for {project_id} not found")

    # 读 project
    cache = app.state.cache
    project = cache.get(project_id) if cache else None
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {project_id} not in cache")

    # 读 chat_id override
    try:
        body = await request.json()
    except Exception:  # noqa: BLE001
        body = {}
    if not isinstance(body, dict):
        body = {}
    chat_id = body.get("chat_id") or mapping.chat_id
    if not chat_id:
        raise HTTPException(status_code=400, detail="chat_id not specified")

    from src.bot.templates import render_broadcast

    now = datetime.now(timezone.utc)
    text = render_broadcast(project, mapping, now, exceeded_threshold=False)

    try:
        await bot_service.send_message(chat_id, text)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"telegram send failed: {e}")

    return {
        "ok": True,
        "chat_id": chat_id,
        "message_preview": text,
    }


@router.get("/groups")
async def get_groups(request: Request):
    """返回从 mapping sheet 提取的 (chat_id, 备注) 去重列表(用于新增项目表单的群下拉)。

    只包含 enabled=True 的 mapping;按 chat_id 排序;chat_id 是字符串形式。
    """
    app = request.app
    mapping_repo = app.state.mapping_repo
    try:
        mappings = await load_mappings(app, mapping_repo, "load_all")
    except Exception as e:  # noqa: BLE001
        log.exception("mapping load failed for /api/groups")
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    return {"groups": _unique_groups(mappings)}


# === 群视角管理(/groups 页面用) ===

class NewGroupBody(BaseModel):
    chat_id: str
    project_id: str = ""  # 可选:不关联任何项目也能创建纯群映射
    note: str = ""
    enabled: bool = True


class UpdateGroupBody(BaseModel):
    note: str
    enabled: bool


class UpdateGroupProjectsBody(BaseModel):
    project_ids: list[str]  # desired set of project_ids;空字符串被忽略


class OnlineCheckConfigBody(BaseModel):
    """在架监控配置(网页端可编辑)。"""
    online_check_interval_hours: int = 24
    online_check_max_attempts: int = 3
    online_check_retry_interval_minutes: int = 5
    online_check_proxy_api_url: str = ""
    online_check_default_country: str = ""


@router.get("/config/online-check")
async def get_online_check_config(request: Request):
    """返回当前在架监控配置(从内存BroadcastConfig 读)。"""
    app = request.app
    scheduler = getattr(app.state, "scheduler", None)
    # scheduler 不一定有 BroadcastConfig 直接暴露;从 store.cfg 拿
    from src.scheduler.config import BroadcastConfig
    cfg = BroadcastConfig()  # 默认;具体值由 scheduler 持有
    # 尝试从 store / cache 拿实际配置
    store = getattr(app.state, "store", None)
    if store is not None and hasattr(store, "cfg"):
        cfg = store.cfg
    return {
        "online_check_interval_hours": cfg.online_check_interval_hours,
        "online_check_max_attempts": cfg.online_check_max_attempts,
        "online_check_retry_interval_minutes": cfg.online_check_retry_interval_minutes,
        "online_check_proxy_api_url": cfg.online_check_proxy_api_url,
        "online_check_default_country": cfg.online_check_default_country,
    }


@router.put("/config/online-check")
async def put_online_check_config(body: OnlineCheckConfigBody):
    """更新在架监控配置(写到 scheduler.yaml + 触发服务重启)。

    注:触发重启通过 subprocess 调 systemctl(需 NOPASSWD 配置)。
    """
    import subprocess
    from pathlib import Path
    from src.config import write_scheduler_config, load_config
    from src.scheduler.config import BroadcastConfig

    # 先尝试用现有 store 的 cfg 做基础
    # 这里只能拿到部分字段;BroadcastConfig 含很多字段,
    # 我们用现有值作为 base,只更新 in-shelf check 字段
    app = request.app
    # 从 store / cache 拿现有 cfg
    base_cfg = None
    store = getattr(app.state, "store", None)
    if store is not None and hasattr(store, "cfg"):
        base_cfg = store.cfg
    if base_cfg is None:
        base_cfg = BroadcastConfig()

    # 覆盖在架监控字段
    base_cfg.online_check_interval_hours = body.online_check_interval_hours
    base_cfg.online_check_max_attempts = body.online_check_max_attempts
    base_cfg.online_check_retry_interval_minutes = body.online_check_retry_interval_minutes
    base_cfg.online_check_proxy_api_url = body.online_check_proxy_api_url
    base_cfg.online_check_default_country = body.online_check_default_country

    # 写 yaml
    scheduler_yaml = Path("/etc/checkgprobot/scheduler.yaml")
    if not scheduler_yaml.exists():
        # fallback: 相对路径(开发环境)
        from src.config import _env
        alt = _env("CHECKGPROBOT_SCHEDULER_CONFIG")
        if alt:
            scheduler_yaml = Path(alt)
        else:
            scheduler_yaml = Path("config/scheduler.yaml")
    try:
        write_scheduler_config(scheduler_yaml, base_cfg)
    except Exception as e:  # noqa: BLE001
        log.exception("write_scheduler_config failed")
        raise HTTPException(status_code=500, detail=f"write failed: {e}")

    # 触发重启
    restart_ok = False
    restart_err = None
    try:
        result = subprocess.run(
            ["sudo", "-n", "systemctl", "restart", "checkgprobot"],
            capture_output=True, text=True, timeout=10,
        )
        restart_ok = (result.returncode == 0)
        if not restart_ok:
            restart_err = (result.stderr or result.stdout or "").strip() or f"exit {result.returncode}"
    except FileNotFoundError:
        restart_err = "sudo not found"
    except subprocess.TimeoutExpired:
        restart_err = "restart timeout"
    except Exception as e:  # noqa: BLE001
        restart_err = f"{type(e).__name__}: {e}"

    return {
        "ok": True,
        "config_path": str(scheduler_yaml),
        "restart_ok": restart_ok,
        "restart_message": restart_err or "服务已重启",
    }


@router.get("/groups/manage")
async def get_groups_manage(request: Request):
    """列出所有按 chat_id 聚合的群,带项目列表 + 启用状态(给 /groups 管理页)。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    try:
        groups = await asyncio.to_thread(mapping_repo.load_all_grouped)
    except Exception as e:  # noqa: BLE001
        log.exception("load_all_grouped failed")
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    return {
        "groups": [
            {
                "chat_id": g.chat_id,
                "note": g.note,
                "projects": g.projects,
                "enabled_state": g.enabled_state,
                "last_broadcast_at": g.last_broadcast_at,
            }
            for g in groups
        ]
    }


@router.post("/groups/manage", status_code=201)
async def post_groups_manage(request: Request, body: NewGroupBody):
    """创建新群(写入该 chat_id 的第一条 mapping)。chat_id 必须唯一。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    chat_id = (body.chat_id or "").strip()
    project_id = (body.project_id or "").strip()
    if not chat_id or not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="chat_id must be signed integer")
    # project_id 现在可选 — 可以创建"纯群映射"(后续再关联项目)
    try:
        exists = await asyncio.to_thread(mapping_repo.chat_id_exists, chat_id)
        if exists:
            raise HTTPException(status_code=409, detail=f"chat_id '{chat_id}' 已存在")
        await asyncio.to_thread(
            mapping_repo.create_group,
            chat_id=chat_id,
            project_id=project_id,  # 可能为空
            note=body.note.strip(),
            enabled=body.enabled,
        )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        log.exception("create_group failed (chat_id=%s)", chat_id)
        raise _sheet_write_error(e)
    await refresh_mappings(app)  # 写完立刻回源
    return {"chat_id": chat_id, "project_id": project_id, "note": body.note.strip(), "enabled": body.enabled}


@router.put("/groups/manage/{chat_id}")
async def put_groups_manage(request: Request, chat_id: str, body: UpdateGroupBody):
    """更新该 chat_id 下所有 mapping 的 note + enabled。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    if not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="invalid chat_id")
    try:
        await asyncio.to_thread(
            mapping_repo.update_group,
            chat_id=chat_id,
            note=body.note.strip(),
            enabled=body.enabled,
        )
    except Exception as e:  # noqa: BLE001
        log.exception("update_group failed (chat_id=%s)", chat_id)
        raise _sheet_write_error(e)
    await refresh_mappings(app)  # 写完立刻回源
    return {"chat_id": chat_id, "note": body.note.strip(), "enabled": body.enabled}


@router.delete("/groups/manage/{chat_id}")
async def delete_groups_manage(request: Request, chat_id: str):
    """软删除:把该 chat_id 下所有 mapping 的 enabled 设为 FALSE。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    if not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="invalid chat_id")
    try:
        await asyncio.to_thread(mapping_repo.disable_group, chat_id)
    except Exception as e:  # noqa: BLE001
        log.exception("disable_group failed (chat_id=%s)", chat_id)
        raise _sheet_write_error(e)
    await refresh_mappings(app)  # 写完立刻回源
    return {"chat_id": chat_id, "deleted": True}


@router.put("/groups/manage/{chat_id}/projects")
async def put_groups_manage_projects(request: Request, chat_id: str, body: UpdateGroupProjectsBody):
    """同步该 chat_id 下的映射行成给定 project_ids 集合。

    - 项目号不在集合里:删掉那一行(真删,不是改 enabled)
    - 集合里没有的行:追加新行
    - 已有行的 enabled 不动(群级启用/停用由 PUT /groups/manage/{chat_id} 管)
    """
    app = request.app
    mapping_repo = app.state.mapping_repo
    if not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="invalid chat_id")
    try:
        await asyncio.to_thread(
            mapping_repo.set_group_projects, chat_id, body.project_ids
        )
    except Exception as e:  # noqa: BLE001
        log.exception("set_group_projects failed (chat_id=%s)", chat_id)
        raise _sheet_write_error(e)
    await refresh_mappings(app)  # 写完立刻回源
    return {"chat_id": chat_id, "project_ids": body.project_ids}


@router.post("/groups/manage/{chat_id}/test-send")
async def post_groups_manage_test_send(request: Request, chat_id: str):
    """测试发送:用该群下第一个 project 的当前 cache 对象生成广播文案并发送。"""
    app = request.app
    mapping_repo = app.state.mapping_repo
    cache = app.state.cache
    bot_service = app.state.bot_service
    if bot_service is None:
        raise HTTPException(status_code=503, detail="Telegram bot not configured")
    if not _CHAT_ID_RE.match(chat_id):
        raise HTTPException(status_code=400, detail="invalid chat_id")

    try:
        mappings = await asyncio.to_thread(mapping_repo.load_all)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"mapping load failed: {e}")
    group = [m for m in mappings if m.chat_id == chat_id]
    if not group:
        raise HTTPException(status_code=404, detail=f"no mapping for chat_id {chat_id}")
    if not all(m.enabled for m in group):
        raise HTTPException(status_code=400, detail="group disabled")

    # 取该 chat_id 下第一个有 project_id 的 mapping(纯群映射的行跳过)
    first = next((m for m in group if m.project_id), None)
    if first is None:
        raise HTTPException(
            status_code=400,
            detail="群下没有关联任何项目,无法渲染广播文案(请先在项目详情里关联此群)",
        )
    project = cache.get(first.project_id) if cache else None
    if project is None:
        raise HTTPException(status_code=404, detail=f"project {first.project_id} not in cache")

    from src.bot.templates import render_broadcast

    now = datetime.now(timezone.utc)
    from src.models.project import Mapping as MappingModel
    text = render_broadcast(project, MappingModel(
        project_id=first.project_id, chat_id=chat_id, note=first.note, enabled=True,
    ), now, exceeded_threshold=False)
    try:
        await bot_service.send_message(chat_id, text)
    except Exception as e:  # noqa: BLE001
        raise HTTPException(status_code=502, detail=f"telegram send failed: {e}")
    return {"ok": True, "chat_id": chat_id, "message_preview": text}


@router.post("/projects")
async def post_project(request: Request, body: NewProjectBody):
    """新增项目(网页表单提交入口)。

    流程:
    1. 校验 project_id 唯一(cache + sheet 都查)
    2. 在 master spreadsheet append 新行,默认状态"已下单"
    3. 若 body.mapping 提供,在 mapping sheet upsert(enabled=True)
    4. 重新拉整个 sheet 更新 cache(确保一致性)
    5. 返回新项目 id

    错误:
    - 409 Conflict:project_id 已存在
    - 422 Unprocessable Entity:必填字段缺失 / chat_id 不是整数
    - 502 Bad Gateway:gspread 写 sheet 失败
    """
    from src.config import AppConfig

    app = request.app
    cfg: AppConfig = app.state.cfg
    cache = app.state.cache
    sheet_repo = app.state.sheet_repo
    mapping_repo = app.state.mapping_repo

    pid = body.project_id.strip()
    if not pid:
        raise HTTPException(status_code=422, detail="project_id is empty")

    # 1. 校验唯一 —— 先查 cache(快),再扫 sheet(防 cache 过期)
    if cache.get(pid) is not None:
        raise HTTPException(
            status_code=409,
            detail=f"project_id '{pid}' already exists in cache",
        )
    master = next((s for s in cfg.spreadsheets if s.role == "master"), None)
    if master is None:
        raise HTTPException(status_code=500, detail="no master spreadsheet configured")
    try:
        existing_row = await asyncio.to_thread(
            sheet_repo.find_row_by_project_id, master.id, master.name, pid
        )
    except Exception as e:  # noqa: BLE001
        log.exception("find_row_by_project_id failed for new project %s", pid)
        raise HTTPException(status_code=502, detail=f"sheet lookup failed: {e}")
    if existing_row is not None:
        raise HTTPException(
            status_code=409,
            detail=f"project_id '{pid}' already exists in sheet at row {existing_row}",
        )

    # 2. 写 sheet
    values = {
        "project_id": pid,
        "status": "已下单",  # 固定默认
        "project_name": body.project_name.strip(),
        "package_name": body.package_name.strip(),
        "launch_region": body.launch_region.strip(),
        "store_url": body.store_url.strip(),
        # === WW 项目基础字段 ===
        "a_package": body.a_package.strip(),
        "open_service_url": body.open_service_url.strip(),
        "adjust_key": body.adjust_key.strip(),
        "b_entry_name": body.b_entry_name.strip(),
        # === info 字段(空字符串也会被写入对应列,append_row 通过 HeaderDetector 跳过缺失列)===
        "class_name": body.class_name.strip(),
        "privacy_policy": body.privacy_policy.strip(),
        "sha1": body.sha1.strip(),
        "sha256": body.sha256.strip(),
        "hash_value": body.hash_value.strip(),
    }
    try:
        await asyncio.to_thread(
            sheet_repo.append_row, master.id, master.name, values
        )
    except Exception as e:  # noqa: BLE001
        log.exception("append_row failed for new project %s", pid)
        raise HTTPException(status_code=502, detail=f"sheet append failed: {e}")

    # 2.5 项目已创建成功(sheet 已写入)→ 通知 gp-packer-server
    #     后台任务里发,不阻塞本请求;发失败只记日志 + 告警管理员群,
    #     绝不回滚已创建的项目。
    from src.web.gp_notify import schedule_project_created_notify

    notify_task = schedule_project_created_notify(app, project_id=pid, values=values)

    # 3. mapping(可选)
    if body.mapping is not None:
        mapping = MappingModel(
            project_id=pid,
            chat_id=str(body.mapping.chat_id),
            note=body.mapping.note.strip(),
            enabled=True,
            last_broadcast_at=None,
        )
        try:
            await asyncio.to_thread(mapping_repo.upsert, mapping)
        except Exception as e:  # noqa: BLE001
            log.exception("mapping upsert failed for new project %s", pid)
            # sheet 已经写了,mapping 失败不回滚(让用户手动修复)
        finally:
            # 无论成功失败都立刻回源：失败时可能只写了一半，缓存里的旧映射不能继续用。
            await refresh_mappings(app)

    # 3.5 新建订单 → 往管理群发一条通知（用户 2026-12-14：新建完要通知美术/技术开工）。
    #     - 不受 body.mapping is None 限制：没选客户群的新订单也要通知管理群；
    #     - 必须在下面 4.5 的「新建即播报」之前发：它会 mark_covered，
    #       让 ORDERED 状态播报不再给管理群补一份（一次变化管理群恰好一条）；
    #     - 开关默认关；发送失败只记日志，不回滚项目、不抛异常；
    #     - 同一 project_id 只发一条（重复提交/重试不会重复通知）。
    try:
        from src.bot.new_order_notify import send_new_order_notification

        await send_new_order_notification(
            app,
            project_id=pid,
            project_name=values["project_name"],
            package_name=values["package_name"],
            status=values["status"],
            chat_id=str(body.mapping.chat_id) if body.mapping is not None else "",
            note=body.mapping.note.strip() if body.mapping is not None else "",
            a_package=values["a_package"],
            open_service_url=values["open_service_url"],
            adjust_key=values["adjust_key"],
        )
    except Exception:  # noqa: BLE001 —— 通知是附加动作，不能连累项目创建
        log.exception("new order notify failed (project=%s)", pid)

    # 4. 刷新 cache(整张 sheet 重读,确保一致)
    try:
        new_projects = await asyncio.to_thread(sheet_repo.fetch_all, cfg.spreadsheets)
        cache.replace(new_projects)
    except Exception as e:  # noqa: BLE001
        log.exception("cache refresh failed after new project %s", pid)
        # cache 暂留旧数据,但 sheet 已成功,下次 refresh 会同步

    # 4.5 新建项目即播报(2026-12-09 线上事故:新建项目本身不播报,只能等下一次
    #     refresh 的 diff;如果那次正好是重启后的第一次 refresh,变化会被永久吞掉)。
    #     这里直接把新项目塞进待播队列并立刻播,不再依赖下一次 refresh。
    broadcast_svc = getattr(app.state, "broadcast_svc", None)
    refresher = getattr(app.state, "refresher", None)
    if body.mapping is not None and broadcast_svc is not None and refresher is not None:
        new_p = cache.get(pid)
        if new_p is not None:
            try:
                # note_status_change 会同步 refresher 的快照,避免下次 refresh 再播一遍
                refresher.note_status_change(new_p)
                await broadcast_svc.broadcast_pending_changes(refresher)
            except Exception:  # noqa: BLE001
                log.exception("broadcast after project create failed (project=%s)", pid)

            # 2026-12-10（TTR-6546 / TTR-0677 双播）：新建项目不写 project_state，
            # 而重启后的第一次 refresh 用库里的 project_state 当旧状态 —— 库里没有这行
            # 就被判成「变化」再播一遍。这里在**真的播出去之后**补写一行；
            # 播报之前就写的话，进程若在发送前挂掉，这条变化会被永久吞掉。
            try:
                from src.web import broadcast_dedup

                if broadcast_dedup.already_sent(pid, new_p.status):
                    _store = getattr(app.state, "store", None)
                    if (
                        _store is not None
                        and new_p.status is not None
                        and new_p.status_changed_at is not None
                    ):
                        await asyncio.to_thread(
                            _store.upsert_project_state,
                            new_p.project_id,
                            new_p.status.value,
                            new_p.status_changed_at,
                        )
            except Exception:  # noqa: BLE001
                log.exception("project_state upsert failed after create (project=%s)", pid)

    # 5. 写对账表(可选:如果配了 reconciliation sheet 且传了 amount)
    #    对账表失败不阻塞项目创建,只记日志
    reconciliation_warning = None
    if body.amount is not None:
        recon = cfg.get_spreadsheet_by_role("reconciliation")
        if recon is not None:
            try:
                await asyncio.to_thread(
                    sheet_repo.append_reconciliation,
                    recon.id, recon.name, pid, body.amount,
                )
            except Exception as e:  # noqa: BLE001
                log.exception("reconciliation write failed (project=%s)", pid)
                reconciliation_warning = (
                    f"项目已创建,但对账表写入失败: {type(e).__name__}: {e}"
                )

    return {
        "ok": True,
        "project_id": pid,
        "status": "已下单",
        "mapping_chat_id": body.mapping.chat_id if body.mapping else None,
        "amount": body.amount,
        "reconciliation_warning": reconciliation_warning,
        # gp-packer 通知:scheduled = 已在后台排队发送;skipped = 没发(未启用/未配置 token)
        "gp_notify": "scheduled" if notify_task is not None else "skipped",
    }
