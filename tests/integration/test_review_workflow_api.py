from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

VPS_SECRET = "https://host.invalid/remote?key=SECRET password=SECRET"


def _project_with_vps(value: str = VPS_SECRET) -> Project:
    """带一个已配置 vps_info 列的项目；VPS 凭据来自项目数据，不再手工录入。"""
    return Project(
        project_id="PRJ-1",
        project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(
                name="VPS虚拟机信息", value=value, column_index=2, row_index=2,
                recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([_project_with_vps()])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    return TestClient(app, headers={"X-Review-API-Key": "correct-token"}), store


def test_review_api_requires_configured_token(client):
    http, _ = client
    http.app.state.review_api_key = ""
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": "correct-token"})
    assert response.status_code == 401


def test_review_api_rejects_missing_token(client):
    http, _ = client
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": ""})
    assert response.status_code == 401


def test_review_api_rejects_wrong_token(client):
    http, _ = client
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": "wrong-token"})
    assert response.status_code == 401


def test_review_api_accepts_correct_token(client):
    http, _ = client
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": "correct-token"})
    assert response.status_code == 200


def test_review_page_requires_configured_token(client):
    http, _ = client
    http.app.state.review_api_key = ""
    response = http.get("/review", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/review/login"


def test_review_page_without_auth_returns_no_dashboard_data_or_cookie(client):
    http, _ = client
    response = http.get("/review", headers={"X-Review-API-Key": ""}, follow_redirects=False)
    assert response.status_code == 303
    assert "PRJ-1" not in response.text
    assert "correct-token" not in response.text
    assert "set-cookie" not in response.headers


def test_review_login_page_is_generic_and_contains_no_key_or_project_data(client):
    http, _ = client
    response = http.get("/review/login")
    assert response.status_code == 200
    assert 'name="key"' in response.text
    assert "PRJ-1" not in response.text
    assert "correct-token" not in response.text
    assert "correct-token" not in str(response.url)


def test_review_login_rejects_wrong_key_without_setting_cookie(client):
    http, _ = client
    response = http.post("/review/login", data={"key": "wrong-token"}, follow_redirects=False)
    assert response.status_code == 401
    assert "set-cookie" not in response.headers
    assert "correct-token" not in response.text


def test_review_login_sets_session_cookie_without_exposing_the_key(client):
    http, _ = client
    response = http.post(
        "/review/login", data={"key": "correct-token", "actor": "alice"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/review"
    raw_cookie = response.headers["set-cookie"]
    cookie = raw_cookie.lower()
    assert "review_session=" in cookie
    assert "correct-token" not in raw_cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie


def test_review_login_rate_limits_repeated_failures(client):
    http, _ = client
    for _ in range(5):
        failed = http.post("/review/login", data={"key": "wrong-token"}, follow_redirects=False)
        assert failed.status_code == 401
    blocked = http.post("/review/login", data={"key": "correct-token"}, follow_redirects=False)
    assert blocked.status_code == 429


def test_review_page_accepts_authenticated_header_without_planting_cookie(client):
    http, _ = client
    response = http.get("/review", headers={"X-Review-API-Key": "correct-token"})
    assert response.status_code == 200
    assert "提审工作台" in response.text
    assert "PRJ-1" in response.text
    assert "set-cookie" not in response.headers


def test_review_page_accepts_session_cookie(client):
    http, _ = client
    login = http.post("/review/login", data={"key": "correct-token"}, follow_redirects=False)
    assert login.status_code == 303
    response = http.get("/review", headers={"X-Review-API-Key": ""})
    assert response.status_code == 200
    assert "提审工作台" in response.text


def test_review_page_rejects_raw_key_cookie(client):
    http, _ = client
    http.cookies.set("review_api_key", "correct-token")
    response = http.get("/review", headers={"X-Review-API-Key": ""}, follow_redirects=False)
    assert response.status_code == 303


def test_review_logout_revokes_session(client):
    http, _ = client
    http.post("/review/login", data={"key": "correct-token"}, follow_redirects=False)
    assert http.get("/review", headers={"X-Review-API-Key": ""}).status_code == 200
    logout = http.post("/review/logout", follow_redirects=False)
    assert logout.status_code == 303
    after = http.get("/review", headers={"X-Review-API-Key": ""}, follow_redirects=False)
    assert after.status_code == 303
    assert after.headers["location"] == "/review/login"


def test_review_api_session_cookie_auth_works_for_browser_requests(client):
    http, _ = client
    login = http.post("/review/login", data={"key": "correct-token"}, follow_redirects=False)
    assert login.status_code == 303
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": ""})
    assert response.status_code == 200


def test_review_api_rejects_raw_key_cookie(client):
    http, _ = client
    http.cookies.set("review_api_key", "correct-token")
    response = http.get("/api/review/vps", headers={"X-Review-API-Key": ""})
    assert response.status_code == 401


def test_vps_endpoint_is_disabled_and_task_round_trips(client):
    http, store = client
    disabled = http.post("/api/review/vps", json={
        "project_id": "PRJ-1", "label": "Review host", "host": "review.example.test", "enabled": True,
    })
    assert disabled.status_code == 410
    assert "review.example.test" not in disabled.text

    created = http.post("/api/review/tasks", json={
        "project_id": "PRJ-1", "source": "web", "task_id": "forged", "status": "completed",
        "created_at": "2000-01-01T00:00:00+00:00",
    })
    assert created.status_code == 201
    payload = created.json()
    # queued 是创建响应独有的提示字段（列表/详情接口不带），比对前先摘掉。
    assert payload["queued"] is False
    task = {key: value for key, value in payload.items() if key != "queued"}
    assert task["task_id"] != "forged"
    assert task["status"] == "waiting_human"
    assert task["created_at"].startswith("20")
    assert task["vps_id"].startswith("vps-")
    assert "SECRET" not in created.text
    assert store.get_review_task(task["task_id"]) is not None
    assert http.get("/api/review/tasks", params={"project_id": "PRJ-1"}).json()["tasks"] == [task]
    assert http.get(f"/api/review/tasks/{task['task_id']}").json() == task


def test_task_requires_existing_project(client):
    http, _ = client
    response = http.post("/api/review/tasks", json={"project_id": "missing", "source": "web"})
    assert response.status_code == 404


def test_task_requires_exactly_one_configured_vps(client):
    http, _ = client
    http.app.state.cache.replace([Project(project_id="PRJ-1", project_name="Test project")])
    missing = http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert missing.status_code == 409
    assert missing.json()["detail"] == "project must have exactly one configured VPS"


def test_task_rejects_an_empty_vps_column(client):
    http, _ = client
    http.app.state.cache.replace([_project_with_vps("   ")])
    response = http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 409


def test_task_rejects_two_configured_vps_columns(client):
    http, _ = client
    project = _project_with_vps()
    project.sheets.append(SheetView(
        spreadsheet_id="ss2",
        sheet_name="第二张表",
        fields=[Field(
            name="VPS信息", value="https://other.invalid/remote", column_index=3, row_index=2,
            recognized_as="vps_info",
        )],
        fetched_at=datetime.now(timezone.utc),
    ))
    http.app.state.cache.replace([project])
    response = http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 409


def test_vps_listing_never_exposes_a_host_or_the_secret(client):
    http, _ = client
    http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    listing = http.get("/api/review/vps", params={"project_id": "PRJ-1"})
    assert listing.status_code == 200
    entry = listing.json()["vps"][0]
    assert entry["vps_id"].startswith("vps-")
    assert "host" not in entry
    assert "SECRET" not in listing.text


def test_vps_form_submission_is_disabled(client):
    http, _ = client
    response = http.post("/api/review/vps", data={
        "project_id": "PRJ-1", "label": "Browser host", "host": "review.example.test", "enabled": "true",
    })
    assert response.status_code == 410
    assert "review.example.test" not in response.text


def test_task_form_submission_is_accepted_and_creates_waiting_task(client):
    http, _ = client
    response = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 201
    assert response.json()["status"] == "waiting_human"


def test_list_vps_returns_service_unavailable_without_workflow(client):
    http, _ = client
    http.app.state.review_workflow = None
    response = http.get("/api/review/vps")
    assert response.status_code == 503
