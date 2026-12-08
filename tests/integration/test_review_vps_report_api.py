"""VPS 结果回传接口（/api/review/vps-canary、/api/review/vps-report）的集成测试。

这两条路由公网可达（nginx 里放行 Basic Auth），所以重点测鉴权：
令牌无效、已用过、任务不存在 —— 必须回同一句文案，不泄露任何信息。
"""
import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.review.vps_report import KIND_CANARY, KIND_REPORT, mint_token
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

SECRET = "s" * 32
VPS_CELL = (
    "https://host.invalid/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)
UNAUTHORIZED = "invalid vps report token"


def _bind_machine(app, project_id: str = "PRJ-1") -> str:
    """第 ② 步之后建任务要求项目绑定一台机器（机器表是唯一来源）。"""
    store = getattr(app.state, "vps_machine_store", None)
    if store is None:
        return ""
    machine = store.create(
        provider="kuniao", share_url="https://host.invalid/i/remote/1?type=share&key=K",
        password="PW", external_no="1",
    )
    store.bind(machine["machine_id"], project_id)
    return machine["machine_id"]


def _project() -> Project:
    return Project(
        project_id="PRJ-1",
        project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(
                name="VPS虚拟机信息", value=VPS_CELL, column_index=2, row_index=2,
                recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = SECRET
    app = create_app(cfg, store, MagicMock(), MagicMock())
    _bind_machine(app)
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    task = app.state.review_workflow.start_task("PRJ-1", "web")
    return TestClient(app), app, store, task


def _header(token: str) -> dict[str, str]:
    return {"X-Vps-Report-Token": token}


# ---------- canary ----------


def test_canary_accepts_valid_token(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_CANARY)
    response = http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header(token))
    assert response.status_code == 200
    assert response.json() == {"ok": True}


def test_arrivals_are_counted_accepted_and_rejected(env):
    """到达计数只给诊断用：worker 靠它区分「命令没到 VPS」和「到了但被拒」。"""
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.reset_arrivals(task.task_id, KIND_CANARY)

    bad = http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header("1.bad"))
    assert bad.status_code == 401
    good = http.post(f"/api/review/vps-canary/{task.task_id}",
                     headers=_header(mint_token(SECRET, task.task_id, KIND_CANARY)))
    assert good.status_code == 200

    stats = registry.arrivals(task.task_id, KIND_CANARY)
    assert stats == {"total": 2, "accepted": 1, "rejected": 1}


def test_arrival_counting_does_not_change_the_public_response(env):
    """计数是内部诊断：对外仍然只有同一句 401 文案，不泄露任何信息。"""
    http, app, store, task = env
    response = http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header("1.bad"))
    assert response.status_code == 401
    assert response.json() == {"detail": UNAUTHORIZED}   # 响应体一个字都没多


def test_token_is_single_use(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_CANARY)
    assert http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header(token)).status_code == 200
    replay = http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header(token))
    assert replay.status_code == 401
    assert replay.json()["detail"] == UNAUTHORIZED


def test_rejects_missing_header(env):
    http, app, store, task = env
    response = http.post(f"/api/review/vps-canary/{task.task_id}")
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_rejects_wrong_token(env):
    http, app, store, task = env
    response = http.post(
        f"/api/review/vps-canary/{task.task_id}",
        headers=_header("1700000000.not-a-real-signature"),
    )
    assert response.status_code == 401


def test_rejects_token_for_another_task(env):
    http, app, store, task = env
    other = mint_token(SECRET, "some-other-task", KIND_CANARY)
    response = http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header(other))
    assert response.status_code == 401


def test_unknown_task_looks_the_same_as_bad_token(env):
    """任务不存在不能被区分出来，否则就成了任务枚举接口。"""
    http, app, store, task = env
    token = mint_token(SECRET, "no-such-task", KIND_CANARY)
    response = http.post("/api/review/vps-canary/no-such-task", headers=_header(token))
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_rejects_when_secret_not_configured(env):
    http, app, store, task = env
    app.state.vps_report_secret = ""
    token = mint_token(SECRET, task.task_id, KIND_CANARY)
    assert http.post(
        f"/api/review/vps-canary/{task.task_id}", headers=_header(token)
    ).status_code == 401


# ---------- report ----------


def test_report_delivers_size_and_sha256(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_REPORT)
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    response = http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers=_header(token),
        data={"size": "63690932", "sha256": "AB" * 32},
    )
    assert response.status_code == 200
    payload = asyncio.run(registry.wait(task.task_id, KIND_REPORT, 1))
    assert payload == {"size": 63690932, "sha256": "AB" * 32}


def test_report_accepts_json_body(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_REPORT)
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    response = http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers={**_header(token), "Content-Type": "application/json"},
        json={"size": 12, "sha256": "CD" * 32},
    )
    assert response.status_code == 200
    payload = asyncio.run(registry.wait(task.task_id, KIND_REPORT, 1))
    assert payload == {"size": 12, "sha256": "CD" * 32}


def test_report_carries_vps_error(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_REPORT)
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    response = http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers=_header(token),
        data={"error": "download_failed"},
    )
    assert response.status_code == 200
    payload = asyncio.run(registry.wait(task.task_id, KIND_REPORT, 1))
    assert payload == {"error": "download_failed"}


def test_report_requires_size_and_sha256(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    response = http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers=_header(token),
        data={"size": "12"},
    )
    assert response.status_code == 400


def test_report_rejects_non_numeric_size(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    response = http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers=_header(token),
        data={"size": "big", "sha256": "AB" * 32},
    )
    assert response.status_code == 400


def test_report_writes_audit_without_token(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_REPORT)
    http.post(
        f"/api/review/vps-report/{task.task_id}",
        headers=_header(token),
        data={"size": "1", "sha256": "AB" * 32},
    )
    actions = [entry.action for entry in store.list_review_audit(task.task_id)]
    assert "vps_report_received" in actions
    dumped = " ".join(
        f"{entry.actor}{entry.action}{entry.before}{entry.after}{entry.error}"
        for entry in store.list_review_audit(task.task_id)
    )
    assert token not in dumped


def test_canary_does_not_write_audit(env):
    """canary 只是输入通道自检，不该污染审计。"""
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_CANARY)
    http.post(f"/api/review/vps-canary/{task.task_id}", headers=_header(token))
    actions = [entry.action for entry in store.list_review_audit(task.task_id)]
    assert "vps_report_received" not in actions
