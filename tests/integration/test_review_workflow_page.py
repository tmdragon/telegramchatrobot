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
