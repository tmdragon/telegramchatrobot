from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.review import ReviewVps
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache


@pytest.fixture
def client(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([Project(project_id="PRJ-1", project_name="Test project")])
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
    response = http.get("/review")
    assert response.status_code == 401


def test_review_page_without_auth_returns_no_dashboard_data_or_cookie(client):
    http, _ = client
    response = http.get("/review", headers={"X-Review-API-Key": ""})
    assert response.status_code == 401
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
    response = http.get("/review", headers={"X-Review-API-Key": ""})
    assert response.status_code == 401


def test_review_logout_revokes_session(client):
    http, _ = client
    http.post("/review/login", data={"key": "correct-token"}, follow_redirects=False)
    assert http.get("/review", headers={"X-Review-API-Key": ""}).status_code == 200
    logout = http.post("/review/logout", follow_redirects=False)
    assert logout.status_code == 303
    assert http.get("/review", headers={"X-Review-API-Key": ""}).status_code == 401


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


    http, store = client
    response = http.post("/api/review/vps", json={
        "project_id": "PRJ-1", "label": "Review host", "host": "review.example.test", "enabled": True,
    })
    assert response.status_code == 200
    assert response.json()["host"] == "review.example.test"
    assert http.get("/api/review/vps", params={"project_id": "PRJ-1"}).json()["vps"] == [response.json()]

    created = http.post("/api/review/tasks", json={
        "project_id": "PRJ-1", "source": "web", "task_id": "forged", "status": "completed",
        "created_at": "2000-01-01T00:00:00+00:00",
    })
    assert created.status_code == 201
    task = created.json()
    assert task["task_id"] != "forged"
    assert task["status"] == "waiting_human"
    assert task["created_at"].startswith("20")
    assert store.get_review_task(task["task_id"]) is not None
    assert http.get("/api/review/tasks", params={"project_id": "PRJ-1"}).json()["tasks"] == [task]
    assert http.get(f"/api/review/tasks/{task['task_id']}").json() == task


def test_task_requires_existing_project(client):
    http, _ = client
    response = http.post("/api/review/tasks", json={"project_id": "missing", "source": "web"})
    assert response.status_code == 404


def test_task_requires_exactly_one_enabled_vps(client):
    http, store = client
    missing = http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert missing.status_code == 409
    store.save_review_vps(ReviewVps("one", "One", "192.0.2.1", "PRJ-1"))
    store.save_review_vps(ReviewVps("two", "Two", "192.0.2.2", "PRJ-1"))
    multiple = http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert multiple.status_code == 409


def test_vps_form_submission_is_accepted_and_lists_fixed_vps(client):
    http, _ = client
    response = http.post("/api/review/vps", data={
        "project_id": "PRJ-1", "label": "Browser host", "host": "review.example.test", "enabled": "true",
    })
    assert response.status_code == 200
    assert response.json()["label"] == "Browser host"


def test_task_form_submission_is_accepted_and_creates_waiting_task(client):
    http, store = client
    store.save_review_vps(ReviewVps("one", "One", "192.0.2.1", "PRJ-1"))
    response = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 201
    assert response.json()["status"] == "waiting_human"


def test_list_vps_returns_service_unavailable_without_workflow(client):
    http, _ = client
    http.app.state.review_workflow = None
    response = http.get("/api/review/vps")
    assert response.status_code == 503


@pytest.mark.parametrize("host", [
    "https://review.example.test", "review.example.test/path", "user@review.example.test",
    "review.example.test:22", "-bad.example", "bad..example",
])
def test_vps_host_rejects_urls_paths_credentials_ports_and_invalid_names(client, host):
    http, _ = client
    response = http.post("/api/review/vps", json={
        "project_id": "PRJ-1", "label": "Review host", "host": host, "enabled": True,
    })
    assert response.status_code == 400


def test_vps_accepts_ipv4_and_ipv6_addresses(client):
    http, _ = client
    for index, host in enumerate(("192.0.2.10", "2001:db8::10")):
        response = http.post("/api/review/vps", json={
            "project_id": "PRJ-1", "label": f"host-{index}", "host": host, "enabled": True,
        })
        assert response.status_code == 200
