"""Review workflow dashboard page."""
import secrets

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

router = APIRouter()


def _authenticated(request: Request) -> bool:
    configured = getattr(request.app.state, "review_api_key", "")
    supplied = request.headers.get("x-review-api-key") or request.cookies.get("review_api_key", "")
    return bool(
        isinstance(configured, str)
        and configured
        and secrets.compare_digest(supplied, configured)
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
    form = await request.form()
    supplied = form.get("key", "")
    if (
        not isinstance(configured, str)
        or not configured
        or not isinstance(supplied, str)
        or not secrets.compare_digest(supplied, configured)
    ):
        raise HTTPException(status_code=401, detail="review login failed")
    response = RedirectResponse("/review", status_code=303)
    response.set_cookie(
        "review_api_key",
        configured,
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
    )
    return response


@router.get("/review", response_class=HTMLResponse)
def review_workflow_page(request: Request):
    if not _authenticated(request):
        raise HTTPException(status_code=401, detail="review API authentication required")
    app = request.app
    cache = app.state.cache
    projects = sorted(cache.list_projects(), key=lambda project: project.project_id) if cache else []
    vps = app.state.store.list_review_vps()
    tasks = app.state.store.list_review_tasks()
    tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
    response = app.state.templates.TemplateResponse(
        request=request,
        name="review_workflow.html",
        context={"page_name": "review", "projects": projects, "vps": vps, "tasks": tasks[:20]},
    )
    return response
