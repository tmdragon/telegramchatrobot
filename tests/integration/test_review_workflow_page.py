from pathlib import Path
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.store.db import Store
from src.web.app import create_app


def test_review_page_shows_dashboard_without_manual_host_input(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    assert "提审工作台" in response.text
    assert 'id="task-form"' in response.text
    # VPS 不再手工录入：没有表单、没有主机输入、也不回显 host。
    assert 'id="vps-form"' not in response.text
    assert 'name="host"' not in response.text
    assert "item.host" not in response.text
    assert "Content-Type': 'application/json" in response.text or 'Content-Type: \'application/json\'' in response.text
    assert "new FormData(form)" in response.text
    assert "event.preventDefault()" in response.text


def test_review_page_ships_project_search_picker(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 原生 select 仍是提交用的字段，搜索框只是接管了"选哪个"的过程。
    assert 'name="project_id"' in response.text
    assert "data-project-picker" in response.text
    assert 'id="task-project-search"' in response.text
    assert 'id="task-project-list"' in response.text
    assert "data-picker-status" in response.text
    # 增强后默认不选项目：没选就提交要在这里拦住，而不是丢给后端返 422。
    assert "请先搜索并选择一个项目" in response.text


def test_review_page_puts_task_feedback_next_to_the_form(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 建任务的结果提示必须紧挨着表单。
    assert response.text.index("启动提审准备任务") < response.text.index('id="review-message"')
    assert response.text.index('id="review-message"') < response.text.index('id="task-form"')


def test_create_task_area_is_above_the_info_tables(tmp_path):
    """创建任务要在第一屏：必须排在 VPS 配置表和产物链接表之前。"""
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    text = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review").text

    assert text.index("启动提审准备任务") < text.index("项目 VPS 配置")
    assert text.index("启动提审准备任务") < text.index("项目产物下载链接")
    # 进度展示也在信息表之前。
    assert text.index("任务进度") < text.index("项目 VPS 配置")


def test_review_page_renders_progress_cards_with_step_states(tmp_path):
    """进度卡片要能一眼看出：哪步完成、哪步在跑、哪步等人工。"""
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())
    workflow = app.state.review_workflow

    task = workflow.start_task("PRJ-1", "web") if app.state.cache.get("PRJ-1") else None
    if task is None:
        # 夹具里没有项目时直接塞一条任务，页面渲染只需要 store 里的数据。
        from datetime import datetime, timezone

        from src.models.review import ReviewTask

        now = datetime.now(timezone.utc)
        task = ReviewTask("task-1", "PRJ-1", "vps-1", "running", "web", now, now)
        store.create_review_task(task)
    workflow.plan_steps(task.task_id, [
        "resolve_inputs", "build_aab", "open_remote_desktop", "download_aab_on_vps",
        "verify_sha256", "upload_to_play_console", "submit_for_review",
    ], "worker")
    steps = {s.step_key: s for s in workflow.list_steps(task.task_id)}

    def _drive(key: str, target: str) -> None:
        """按合法转移把步骤推到目标状态（pending → ready → running → 终态）。"""
        step = steps[key]
        if target == "skipped":
            workflow.update_step(step.step_id, "skipped", "worker")
            return
        for status in ("ready", "running", target):
            workflow.update_step(step.step_id, status, "worker")

    _drive("resolve_inputs", "succeeded")
    _drive("build_aab", "skipped")
    _drive("open_remote_desktop", "succeeded")
    _drive("download_aab_on_vps", "running")

    text = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review").text

    assert "review-progress" in text
    assert "review-step--done" in text          # 已完成
    assert "review-step--active" in text        # 进行中
    assert "review-step--pending" in text       # 待执行
    assert "review-step--manual" in text        # 人工步骤标记
    assert "下载 AAB" in text and "解析输入" in text
    assert "已完成 2/7 步" in text
    assert "进行到第 4 步" in text


def test_review_page_is_reachable_from_the_sidebar(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 侧边栏要有入口，并且 data-page-target 让 page-bootstrap 把当前页高亮起来。
    assert 'href="/review"' in response.text
    assert 'data-page-target="review"' in response.text
    assert "提审工作台" in response.text


def test_review_page_loads_picker_module():
    bootstrap = Path(__file__).resolve().parents[2] / "src" / "web" / "static" / "js" / "page-bootstrap.js"
    text = bootstrap.read_text(encoding="utf-8")
    assert 'review: () => import("./review-project-picker.js")' in text


def test_review_page_explains_the_task_runs_itself_and_what_stays_manual(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 页眉也要跟实际行为一致：创建后由 worker 自动领取，不是「交由人工处理」。
    assert "交由人工处理" not in response.text
    assert "由后台 worker 自动领取并按步骤执行" in response.text
    assert "只有 Play Console 上传与提交审核需要人工" in response.text
    # 不再需要 AI 介入：页面不能说「发给 Agent」。
    assert "Agent" not in response.text
    assert "自动领取" in response.text
    assert "不需要把项目编号或任务 ID 发给任何人" in response.text
    # 仍然要人做的只剩 Play Console 上传与提交审核。
    assert "Play Console" in response.text
    assert "上传 AAB" in response.text
    # 访问密码是从项目表读的，不是每次手动输入。
    assert "VPS虚拟机信息" in response.text
    assert "不用手动输入" in response.text
    # 同项目有任务在跑时是排队，不是失败。
    assert "排在它后面" in response.text
    assert "已排队" in response.text


def test_review_page_reloads_after_creating_a_task_so_it_shows_up(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 「最近任务」「任务明细」是服务端渲染的，不重载就看不到刚建的任务；提示要跨重载留下来。
    assert "location.reload()" in response.text
    assert "sessionStorage" in response.text
    # 建完任务的提示同样不能叫人去找 Agent。
    assert "后台会自动领取并按步骤执行" in response.text
