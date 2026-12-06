"""发布流 HTTP 端点：幂等创建、转移、步骤、审批、审计，以及会话身份。"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

PUBLISH_BODY = {
    "project_id": "PRJ-1",
    "package_name": "com.example.app",
    "version_code": 42,
    "target_track": "internal",
    "artifact_sha256": "sha-a",
    "source": "web",
}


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


def _create_task(http) -> dict:
    response = http.post("/api/review/publish/tasks", json=PUBLISH_BODY)
    assert response.status_code == 200
    return response.json()


def test_publish_task_is_created_once_per_idempotency_key(client):
    http, store = client
    first = _create_task(http)
    assert first["created"] is True
    assert first["status"] == "preparing"
    assert first["package_name"] == "com.example.app"
    assert first["version_code"] == 42
    assert first["artifact_sha256"] == "sha-a"

    second = http.post("/api/review/publish/tasks", json=PUBLISH_BODY).json()
    assert second["created"] is False
    assert second["task_id"] == first["task_id"]
    assert len(store.list_review_tasks("PRJ-1")) == 1


def test_publish_task_ignores_client_supplied_identity_fields(client):
    http, store = client
    body = {**PUBLISH_BODY, "task_id": "forged", "status": "completed", "idempotency_key": "forged"}
    task = http.post("/api/review/publish/tasks", json=body).json()
    assert task["task_id"] != "forged"
    assert task["status"] == "preparing"
    stored = store.get_review_task(task["task_id"])
    assert stored.idempotency_key and stored.idempotency_key != "forged"


def test_publish_task_validates_its_input(client):
    http, _ = client
    assert http.post("/api/review/publish/tasks", json={**PUBLISH_BODY, "version_code": 0}).status_code == 400
    assert http.post("/api/review/publish/tasks", json={**PUBLISH_BODY, "project_id": "missing"}).status_code == 404
    assert http.post("/api/review/publish/tasks", json={**PUBLISH_BODY, "artifact_sha256": " "}).status_code == 400


def test_publish_endpoints_require_authentication(client):
    http, _ = client
    anonymous = {"X-Review-API-Key": ""}
    assert http.post("/api/review/publish/tasks", json=PUBLISH_BODY, headers=anonymous).status_code == 401
    assert http.get("/api/review/tasks/missing/audit", headers=anonymous).status_code == 401


def test_illegal_transition_returns_409_and_keeps_the_status(client):
    http, _ = client
    task = _create_task(http)
    response = http.post(f"/api/review/tasks/{task['task_id']}/transition", json={"status": "completed"})
    assert response.status_code == 409
    assert http.get(f"/api/review/tasks/{task['task_id']}").json()["status"] == "preparing"


def test_steps_can_be_planned_and_advanced(client):
    http, _ = client
    task = _create_task(http)
    planned = http.post(
        f"/api/review/tasks/{task['task_id']}/steps",
        json={"step_keys": ["resolve_inputs", "bundles_upload"]},
    )
    assert planned.status_code == 200
    steps = planned.json()["steps"]
    assert [step["step_key"] for step in steps] == ["resolve_inputs", "bundles_upload"]
    assert [step["seq"] for step in steps] == [1, 2]

    step_id = steps[0]["step_id"]
    assert http.post(f"/api/review/steps/{step_id}/transition", json={"status": "succeeded"}).status_code == 409
    assert http.post(f"/api/review/steps/{step_id}/transition", json={"status": "ready"}).status_code == 200
    running = http.post(f"/api/review/steps/{step_id}/transition", json={"status": "running"})
    assert running.status_code == 200
    assert running.json()["attempt"] == 1
    assert http.get(f"/api/review/tasks/{task['task_id']}/steps").json()["steps"][0]["status"] == "running"


def test_step_transition_rejects_unknown_step(client):
    http, _ = client
    response = http.post("/api/review/steps/nope/transition", json={"status": "ready"})
    assert response.status_code == 404


def test_approval_flow_uses_the_session_actor_as_decided_by(client):
    http, store = client
    login = http.post("/review/login", data={"key": "correct-token", "actor": "carol"}, follow_redirects=False)
    assert login.status_code == 303
    browser = {"X-Review-API-Key": ""}

    task = _create_task(http)
    requested = http.post(
        f"/api/review/tasks/{task['task_id']}/approvals",
        json={"step_key": "commit", "action": "commit", "target": "com.example.app:42:internal",
              "request_payload_hash": "payload-1"},
    )
    assert requested.status_code == 201
    approval = requested.json()
    assert approval["decision"] == "pending"
    assert approval["artifact_sha256"] == "sha-a"
    assert http.get(f"/api/review/tasks/{task['task_id']}").json()["status"] == "awaiting_approval"

    decided = http.post(
        f"/api/review/approvals/{approval['approval_id']}/decide",
        json={"decision": "approved", "note": "checked"},
        headers=browser,
    )
    assert decided.status_code == 200
    assert decided.json()["decided_by"] == "carol"
    assert decided.json()["decision"] == "approved"
    assert http.get(f"/api/review/tasks/{task['task_id']}").json()["status"] == "running"
    assert store.list_review_audit(task["task_id"])


def test_approval_is_invalidated_when_the_artifact_changes(client):
    http, store = client
    task = _create_task(http)
    approval = http.post(
        f"/api/review/tasks/{task['task_id']}/approvals",
        json={"step_key": "commit", "action": "commit", "target": "t", "request_payload_hash": "payload-1"},
    ).json()

    stored = store.get_review_task(task["task_id"])
    stored.artifact_sha256 = "sha-b"
    store.update_review_task(stored)

    response = http.post(f"/api/review/approvals/{approval['approval_id']}/decide", json={"decision": "approved"})
    assert response.status_code == 409
    assert store.get_review_approval(approval["approval_id"]).decision == "pending"
    assert http.get(f"/api/review/tasks/{task['task_id']}").json()["status"] == "awaiting_approval"


def test_deciding_twice_is_rejected(client):
    http, _ = client
    task = _create_task(http)
    approval = http.post(
        f"/api/review/tasks/{task['task_id']}/approvals",
        json={"step_key": "commit", "action": "commit", "target": "t", "request_payload_hash": "payload-1"},
    ).json()
    url = f"/api/review/approvals/{approval['approval_id']}/decide"
    assert http.post(url, json={"decision": "rejected"}).status_code == 200
    assert http.post(url, json={"decision": "approved"}).status_code == 409


def test_audit_endpoint_is_read_only_and_carries_the_request_id(client):
    http, _ = client
    task = _create_task(http)
    http.post(
        f"/api/review/tasks/{task['task_id']}/transition",
        json={"status": "running"},
        headers={"X-Request-ID": "req-42"},
    )
    audit = http.get(f"/api/review/tasks/{task['task_id']}/audit").json()["audit"]
    actions = [entry["action"] for entry in audit]
    assert actions == ["task_created", "task_transition"]
    assert audit[1]["request_id"] == "req-42"
    assert audit[1]["before"] == "preparing"
    assert audit[1]["after"] == "running"
    assert "correct-token" not in str(audit)

    for method in ("POST", "PUT", "PATCH", "DELETE"):
        response = http.request(method, f"/api/review/tasks/{task['task_id']}/audit")
        assert response.status_code in (404, 405)


def test_audit_endpoint_rejects_unknown_task_and_clamps_the_limit(client):
    http, _ = client
    assert http.get("/api/review/tasks/missing/audit").status_code == 404
    task = _create_task(http)
    assert http.get(f"/api/review/tasks/{task['task_id']}/audit", params={"limit": 0}).status_code == 200
    assert http.get(f"/api/review/tasks/{task['task_id']}/audit", params={"limit": 99999}).status_code == 200


def test_approval_and_step_endpoints_report_missing_tasks(client):
    http, _ = client
    assert http.get("/api/review/tasks/missing/steps").status_code == 404
    assert http.get("/api/review/tasks/missing/approvals").status_code == 404
    assert http.post("/api/review/tasks/missing/steps", json={"step_keys": ["a"]}).status_code == 404
    assert http.post("/api/review/approvals/missing/decide", json={"decision": "approved"}).status_code == 404


def test_review_page_shows_task_details_for_authenticated_callers(client):
    http, _ = client
    task = _create_task(http)
    http.post(f"/api/review/tasks/{task['task_id']}/steps", json={"step_keys": ["commit"]})
    http.post(
        f"/api/review/tasks/{task['task_id']}/approvals",
        json={"step_key": "commit", "action": "commit", "target": "t", "request_payload_hash": "payload-1"},
    )

    page = http.get("/review")
    assert page.status_code == 200
    assert "任务明细" in page.text
    assert task["task_id"] in page.text
    assert "com.example.app" in page.text
    assert "correct-token" not in page.text
