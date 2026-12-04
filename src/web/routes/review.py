"""Internal API for review VPS assignments and preparation tasks."""
from __future__ import annotations

import secrets

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from src.models.review import ReviewTask, ReviewVps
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


def _vps_json(vps: ReviewVps) -> dict:
    return {"vps_id": vps.vps_id, "label": vps.label, "host": vps.host,
            "project_id": vps.project_id, "enabled": vps.enabled}


def _task_json(task: ReviewTask) -> dict:
    return {"task_id": task.task_id, "project_id": task.project_id, "vps_id": task.vps_id,
            "status": task.status, "source": task.source,
            "created_at": task.created_at.isoformat(), "updated_at": task.updated_at.isoformat(),
            "error": task.error}


def _require_review_key(request: Request) -> None:
    configured = getattr(request.app.state, "review_api_key", "")
    supplied = request.headers.get("x-review-api-key") or request.cookies.get("review_api_key", "")
    if not isinstance(configured, str) or not configured or not secrets.compare_digest(supplied, configured):
        raise HTTPException(status_code=401, detail="review API authentication required")


def _workflow(request: Request):
    _require_review_key(request)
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
    _require_review_key(request)
    tasks = request.app.state.store.list_review_tasks(project_id)
    tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
    return {"tasks": [_task_json(task) for task in tasks]}


@router.get("/tasks/{task_id}")
def get_task(request: Request, task_id: str):
    task = _workflow(request).get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="task not found")
    return _task_json(task)
