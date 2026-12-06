"""Internal API for review VPS assignments, preparation tasks and publish task state."""
from __future__ import annotations

import re
import uuid

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from src.models.review import ReviewApproval, ReviewAudit, ReviewStep, ReviewTask, ReviewVps
from src.web.review_auth import SESSION_COOKIE, authenticate
from src.web.review_workflow import ReviewWorkflowError

router = APIRouter(prefix="/api/review")


class VpsBody(BaseModel):
    project_id: str
    label: str
    host: str
    enabled: bool = True


class TaskBody(BaseModel):
    project_id: str
    source: str = "web"


class PublishTaskBody(BaseModel):
    project_id: str
    package_name: str
    version_code: int
    target_track: str
    artifact_sha256: str
    source: str = "web"


class StepsBody(BaseModel):
    step_keys: list[str]


class StepTransitionBody(BaseModel):
    status: str
    payload_hash: str | None = None
    error: str | None = None


class TaskTransitionBody(BaseModel):
    status: str
    error: str | None = None


class ApprovalBody(BaseModel):
    step_key: str
    action: str
    target: str
    request_payload_hash: str


class ApprovalDecisionBody(BaseModel):
    decision: str
    note: str | None = None


def _vps_json(vps: ReviewVps) -> dict:
    return {"vps_id": vps.vps_id, "label": vps.label, "host": vps.host,
            "project_id": vps.project_id, "enabled": vps.enabled}


def _task_json(task: ReviewTask) -> dict:
    return {"task_id": task.task_id, "project_id": task.project_id, "vps_id": task.vps_id,
            "status": task.status, "source": task.source,
            "created_at": task.created_at.isoformat(), "updated_at": task.updated_at.isoformat(),
            "error": task.error, "package_name": task.package_name,
            "version_code": task.version_code, "target_track": task.target_track,
            "artifact_sha256": task.artifact_sha256}


def _step_json(step: ReviewStep) -> dict:
    return {"step_id": step.step_id, "task_id": step.task_id, "step_key": step.step_key,
            "seq": step.seq, "status": step.status, "attempt": step.attempt,
            "payload_hash": step.payload_hash,
            "started_at": step.started_at.isoformat() if step.started_at else None,
            "finished_at": step.finished_at.isoformat() if step.finished_at else None,
            "error": step.error,
            "updated_at": step.updated_at.isoformat() if step.updated_at else None}


def _approval_json(approval: ReviewApproval) -> dict:
    return {"approval_id": approval.approval_id, "task_id": approval.task_id,
            "step_key": approval.step_key, "action": approval.action, "target": approval.target,
            "artifact_sha256": approval.artifact_sha256,
            "request_payload_hash": approval.request_payload_hash,
            "requested_at": approval.requested_at.isoformat(),
            "requested_by": approval.requested_by,
            "decided_at": approval.decided_at.isoformat() if approval.decided_at else None,
            "decided_by": approval.decided_by, "decision": approval.decision,
            "note": approval.note}


def _audit_json(entry: ReviewAudit) -> dict:
    return {"audit_id": entry.audit_id, "task_id": entry.task_id, "step_key": entry.step_key,
            "actor": entry.actor, "actor_id": entry.actor_id, "action": entry.action,
            "at": entry.at.isoformat(), "before": entry.before, "after": entry.after,
            "request_id": entry.request_id, "error": entry.error}


def _identity(request: Request) -> tuple[str, str | None]:
    """校验请求头密钥或会话 cookie，返回 (actor, actor_id)。"""
    configured = getattr(request.app.state, "review_api_key", "")
    store = getattr(request.app.state, "store", None)
    identity = authenticate(
        store,
        configured,
        request.headers.get("x-review-api-key"),
        request.cookies.get(SESSION_COOKIE),
    )
    if identity is None:
        raise HTTPException(status_code=401, detail="review API authentication required")
    return identity


_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


def _request_id(request: Request) -> str:
    """审计用的请求标识：优先沿用调用方给的 X-Request-ID，否则生成一个。"""
    supplied = request.headers.get("x-request-id", "")
    candidate = supplied.strip() if isinstance(supplied, str) else ""
    if candidate and _REQUEST_ID_RE.fullmatch(candidate):
        return candidate
    return uuid.uuid4().hex


def _workflow(request: Request):
    _identity(request)
    service = getattr(request.app.state, "review_workflow", None)
    if service is None:
        raise HTTPException(status_code=503, detail="review workflow not configured")
    # Startup wiring may replace the initially empty cache with the refresher cache.
    service.cache = request.app.state.cache
    return service


async def _request_data(request: Request, model):
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type == "application/json":
        try:
            return model.model_validate(await request.json())
        except Exception:
            raise HTTPException(status_code=422, detail="invalid JSON request body")
    if content_type == "application/x-www-form-urlencoded" or content_type == "multipart/form-data":
        form = await request.form()
        values = dict(form)
        if model is VpsBody:
            values["enabled"] = values.get("enabled", "").lower() in {"1", "true", "on", "yes"}
        try:
            return model.model_validate(values)
        except Exception:
            raise HTTPException(status_code=422, detail="invalid form request body")
    raise HTTPException(status_code=415, detail="expected JSON or form request body")


@router.post("/vps")
async def configure_vps(request: Request):
    body = await _request_data(request, VpsBody)
    try:
        return _vps_json(_workflow(request).configure_vps(body.project_id, body.label, body.host, body.enabled))
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@router.get("/vps")
def list_vps(request: Request, project_id: str | None = None):
    _workflow(request)
    store = request.app.state.store
    return {"vps": [_vps_json(vps) for vps in store.list_review_vps(project_id)]}


@router.post("/tasks", status_code=201)
async def start_task(request: Request):
    body = await _request_data(request, TaskBody)
    try:
        return _task_json(_workflow(request).start_task(body.project_id, body.source))
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)


@router.get("/tasks")
def list_tasks(request: Request, project_id: str | None = None):
    _identity(request)
    tasks = request.app.state.store.list_review_tasks(project_id)
    tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
    return {"tasks": [_task_json(task) for task in tasks]}


@router.get("/tasks/{task_id}")
def get_task(request: Request, task_id: str):
    task = _workflow(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return _task_json(task)


# ---------- 发布任务（幂等） ----------

@router.post("/publish/tasks")
async def start_publish_task(request: Request):
    body = await _request_data(request, PublishTaskBody)
    actor, actor_id = _identity(request)
    try:
        task, created = _workflow(request).start_publish_task(
            body.project_id, body.package_name, body.version_code, body.target_track,
            body.artifact_sha256, body.source, actor, actor_id, _request_id(request),
        )
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    # 幂等：已存在时返回 200 且 created=false，新建时 created=true。
    return {**_task_json(task), "created": created}


@router.post("/tasks/{task_id}/transition")
async def transition_task(request: Request, task_id: str):
    body = await _request_data(request, TaskTransitionBody)
    actor, actor_id = _identity(request)
    try:
        task = _workflow(request).transition_task(
            task_id, body.status, actor, actor_id, body.error, _request_id(request)
        )
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return _task_json(task)


# ---------- 步骤 ----------

@router.get("/tasks/{task_id}/steps")
def list_steps(request: Request, task_id: str):
    service = _workflow(request)
    if service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"steps": [_step_json(step) for step in service.list_steps(task_id)]}


@router.post("/tasks/{task_id}/steps")
async def plan_steps(request: Request, task_id: str):
    body = await _request_data(request, StepsBody)
    actor, actor_id = _identity(request)
    try:
        steps = _workflow(request).plan_steps(task_id, body.step_keys, actor, actor_id, _request_id(request))
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"steps": [_step_json(step) for step in steps]}


@router.post("/steps/{step_id}/transition")
async def transition_step(request: Request, step_id: str):
    body = await _request_data(request, StepTransitionBody)
    actor, actor_id = _identity(request)
    try:
        step = _workflow(request).update_step(
            step_id, body.status, actor, actor_id, body.payload_hash, body.error, _request_id(request)
        )
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    return _step_json(step)


# ---------- 审批 ----------

@router.get("/tasks/{task_id}/approvals")
def list_approvals(request: Request, task_id: str):
    service = _workflow(request)
    if service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="task not found")
    return {"approvals": [_approval_json(a) for a in service.list_approvals(task_id)]}


@router.post("/tasks/{task_id}/approvals", status_code=201)
async def request_approval(request: Request, task_id: str):
    body = await _request_data(request, ApprovalBody)
    actor, actor_id = _identity(request)
    try:
        approval = _workflow(request).request_approval(
            task_id, body.step_key, body.action, body.target,
            body.request_payload_hash, actor, actor_id, _request_id(request),
        )
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _approval_json(approval)


@router.post("/approvals/{approval_id}/decide")
async def decide_approval(request: Request, approval_id: str):
    body = await _request_data(request, ApprovalDecisionBody)
    actor, actor_id = _identity(request)
    try:
        approval = _workflow(request).decide_approval(
            approval_id, actor, body.decision, body.note, actor_id, _request_id(request)
        )
    except ReviewWorkflowError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return _approval_json(approval)


# ---------- 审计（只读） ----------

@router.get("/tasks/{task_id}/audit")
def list_audit(request: Request, task_id: str, limit: int = 200):
    service = _workflow(request)
    if service.get_task(task_id) is None:
        raise HTTPException(status_code=404, detail="task not found")
    capped = max(1, min(limit, 1000))
    return {"audit": [_audit_json(entry) for entry in service.list_audit(task_id, capped)]}
