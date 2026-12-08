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
    # 这一页有 233 行产物表格，建任务的结果提示放在页首等于看不见：必须紧挨着表单。
    assert response.text.index("启动提审准备任务") < response.text.index('id="review-message"')
    assert response.text.index('id="review-message"') < response.text.index('id="task-form"')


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
