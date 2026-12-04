"""Review workflow dashboard page."""
from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse

router = APIRouter()


@router.get("/review", response_class=HTMLResponse)
def review_workflow_page(request: Request):
    app = request.app
    cache = app.state.cache
    projects = sorted(cache.list_projects(), key=lambda project: project.project_id) if cache else []
    vps = app.state.store.list_review_vps()
    tasks = app.state.store.list_review_tasks()
    tasks.sort(key=lambda task: (task.created_at, task.task_id), reverse=True)
    return app.state.templates.TemplateResponse(
        request=request,
        name="review_workflow.html",
        context={"page_name": "review", "projects": projects, "vps": vps, "tasks": tasks[:20]},
    )
