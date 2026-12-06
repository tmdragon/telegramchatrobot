"""Review workflow dashboard page."""
import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.web.review_auth import (
    SESSION_COOKIE,
    LoginRateLimiter,
    authenticate,
    create_session,
    sanitize_actor,
)

router = APIRouter()


def _limiter(request: Request) -> LoginRateLimiter:
    limiter = getattr(request.app.state, "review_login_limiter", None)
    if limiter is None:
        limiter = LoginRateLimiter()
        request.app.state.review_login_limiter = limiter
    return limiter


def _client_key(request: Request) -> str:
    client = request.client
    return client.host if client else "unknown"


def _identity(request: Request):
    return authenticate(
        request.app.state.store,
        getattr(request.app.state, "review_api_key", ""),
        request.headers.get("x-review-api-key"),
        request.cookies.get(SESSION_COOKIE),
    )


@router.get("/review/login", response_class=HTMLResponse)
def review_login_page(request: Request):
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="review_login.html",
        context={},
    )


@router.post("/review/login")
async def review_login(request: Request):
    configured = getattr(request.app.state, "review_api_key", "")
    limiter = _limiter(request)
    client_key = _client_key(request)
    if not limiter.allow(client_key):
        raise HTTPException(status_code=429, detail="too many failed review logins")
    form = await request.form()
    supplied = form.get("key", "")
    if (
        not isinstance(configured, str)
        or not configured
        or not isinstance(supplied, str)
        or not secrets.compare_digest(supplied, configured)
    ):
        limiter.record_failure(client_key)
        raise HTTPException(status_code=401, detail="review login failed")
    limiter.reset(client_key)
    # 会话 cookie 只存 session id；密钥本身不再写进浏览器。
    session = create_session(request.app.state.store, sanitize_actor(form.get("actor")))
    response = RedirectResponse("/review", status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        session.session_id,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@router.post("/review/logout")
def review_logout(request: Request):
    session_id = request.cookies.get(SESSION_COOKIE)
    if session_id:
        request.app.state.store.revoke_review_session(session_id)
    response = RedirectResponse("/review/login", status_code=303)
    response.delete_cookie(SESSION_COOKIE)
    return response


@router.get("/review", response_class=HTMLResponse)
def review_workflow_page(request: Request):
    if _identity(request) is None:
        raise HTTPException(status_code=401, detail="review API authentication required")
    app = request.app
    cache = app.state.cache
    projects = sorted(cache.list_projects(), key=lambda project: project.project_id) if cache else []
    vps = app.state.store.list_review_vps()
    tasks = app.state.store.list_review_tasks()
    tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
    details = [
        {
            "task": task,
            "steps": app.state.store.list_review_steps(task.task_id),
            "approvals": app.state.store.list_review_approvals(task.task_id),
            "audit": app.state.store.list_review_audit(task.task_id, 20),
        }
        for task in tasks[:5]
    ]
    return app.state.templates.TemplateResponse(
        request=request,
        name="review_workflow.html",
        context={
            "page_name": "review",
            "projects": projects,
            "vps": vps,
            "tasks": tasks[:20],
            "details": details,
        },
    )
