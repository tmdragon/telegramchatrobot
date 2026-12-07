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


def test_review_page_explains_what_waiting_human_asks_of_the_human(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cfg = MagicMock()
    cfg.review_api_key = "test-key"
    app = create_app(cfg, store, MagicMock(), MagicMock())

    response = TestClient(app, headers={"X-Review-API-Key": "test-key"}).get("/review")

    assert response.status_code == 200
    # 建完任务只看到一句 waiting_human 等于什么都没说：页面要写清「等待人工」要人做什么。
    assert "等待人工" in response.text
    assert "发给 Agent" in response.text
    assert "Play Console" in response.text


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
    assert "下一步" in response.text
