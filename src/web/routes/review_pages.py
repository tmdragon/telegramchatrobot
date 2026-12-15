"""Review workflow dashboard page."""
import secrets
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from src.web.review_auth import (
    SESSION_COOKIE,
    SESSION_TTL,
    LoginRateLimiter,
    authenticate,
    create_session,
    sanitize_actor,
)
from src.web.review_progress import build_progress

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


def _artifact_rows(cache) -> list[dict]:
    """按项目列出表里的产物下载链接（artifact_url 列）。

    链接来自表格内容，所以只把 http(s) 的渲染成可点击的 <a>；其它 scheme
    （javascript: 之类）一律当纯文本，避免表格内容变成页面脚本。
    """
    rows: list[dict] = []
    for project in sorted(cache.list_projects(), key=lambda item: item.project_id):
        links: list[dict] = []
        for sheet in project.sheets:
            for field in sheet.fields:
                if field.recognized_as != "artifact_url":
                    continue
                value = str(field.value or "").strip()
                if not value:
                    continue
                links.append({
                    "url": value,
                    "safe": urlsplit(value).scheme.lower() in {"http", "https"},
                })
        rows.append({
            "project_id": project.project_id,
            "project_name": project.project_name or "",
            "links": links,
        })
    return rows


@router.get("/review/login", response_class=HTMLResponse)
def review_login_page(request: Request):
    return request.app.state.templates.TemplateResponse(
        request=request,
        name="review_login.html",
        context={"next": request.query_params.get("next", "/review")},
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
    # 登录后回到原来想去的页面（只接受站内相对路径，避免变成开放跳转）。
    next_path = form.get("next") or request.query_params.get("next") or "/review"
    if not (isinstance(next_path, str) and next_path.startswith("/") and not next_path.startswith("//")):
        next_path = "/review"
    response = RedirectResponse(next_path, status_code=303)
    response.set_cookie(
        SESSION_COOKIE,
        session.session_id,
        # cookie 存活时间跟库里会话的过期时间对齐（SESSION_TTL），否则浏览器会比服务端先丢 cookie，
        # 表现为「明明刚登录过却又 401」。
        max_age=int(SESSION_TTL.total_seconds()),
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
        # 这是给人看的页面，未登录时把人送去登录页；侧边栏导航直接指到这里，
        # 让人看到一坨 401 JSON 没有意义。API 侧（/api/review/*）仍然返回 401。
        return RedirectResponse("/review/login", status_code=303)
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
    # 进度卡片：第一屏就能看到「进行到哪一步 / 哪些完成 / 哪些等人工」。
    retry_store = getattr(app.state, "review_retry_store", None)
    progress = []
    for item in details:
        view = build_progress(item["task"], item["steps"])
        view["retry_pending"] = bool(
            retry_store is not None and retry_store.get(item["task"].task_id) is not None
        )
        progress.append(view)
    return app.state.templates.TemplateResponse(
        request=request,
        name="review_workflow.html",
        context={
            "page_name": "review",
            "projects": projects,
            "vps": vps,
            "artifacts": _artifact_rows(cache) if cache else [],
            "tasks": tasks[:20],
            "details": details,
            "progress": progress,
        },
    )
