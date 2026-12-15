"""gp-packer 构建结果回调接口（/api/review/build-callback）的集成测试。

这条路由公网可达（nginx 里要单独放行 Basic Auth），所以重点测鉴权：
令牌无效、任务没有构建记录、已经处理过、载荷对不上 —— 必须回同一句文案。
"""
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.review import ReviewBuild
from src.review.build_callback import hash_token, mint_callback_token
from src.store.db import Store
from src.store.review_build import ReviewBuildStore
from src.web.app import create_app
from src.web.cache import ProjectCache

UNAUTHORIZED = "invalid build callback token"
VPS_CELL = (
    "https://host.invalid/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)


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
    build_store = ReviewBuildStore(tmp_path / "review.db")
    build_store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    _bind_machine(app)
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.review_build_store = build_store
    task = app.state.review_workflow.start_task("PRJ-1", "web")
    return TestClient(app), app, store, build_store, task


def _seed_build(build_store, task_id: str, *, token: str | None = None) -> str:
    """建一条构建记录，返回明文回调令牌。"""
    plain, digest = (token, None) if token else mint_callback_token()
    if digest is None:
        digest = hash_token(plain)
    build_store.save(ReviewBuild(
        task_id=task_id,
        appid="PRJ-1",
        build_type="aab",
        build_id=12,
        callback_token_hash=digest,
        status="queued",
    ))
    return plain


def _payload(**overrides):
    body = {
        "id": 12,
        "appid": "PRJ-1",
        "build_type": "AAB",
        "status": "succeeded",
        "version_code": 7,
        "finished_at": "2026-12-08T09:44:17",
        "error": None,
        "artifacts": [{"filename": "PRJ-1-release(7).aab", "size": 63690932}],
    }
    body.update(overrides)
    return body


def _url(task_id: str, token: str) -> str:
    return f"/api/review/build-callback/{task_id}?token={token}"


# ---------- 成功 ----------


def test_valid_callback_records_result(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)

    response = http.post(_url(task.task_id, token), json=_payload())

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    row = build_store.get(task.task_id)
    assert row.status == "succeeded"
    assert row.version_code == 7
    assert row.result_received is True
    assert "PRJ-1-release(7).aab" in (row.artifacts or "")


def test_callback_records_failure_detail(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)

    response = http.post(
        _url(task.task_id, token),
        json=_payload(status="failed", error="gradle 编译失败", artifacts=[]),
    )

    assert response.status_code == 200
    row = build_store.get(task.task_id)
    assert row.status == "failed"
    assert row.error == "gradle 编译失败"


def test_callback_writes_audit_without_token(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    http.post(_url(task.task_id, token), json=_payload())

    entries = store.list_review_audit(task.task_id)
    assert any(e.action == "build_result_received" for e in entries)
    dumped = " ".join(f"{e.actor}{e.action}{e.before}{e.after}{e.error}" for e in entries)
    assert token not in dumped


# ---------- 401：同一句文案 ----------


def test_missing_token_is_401(env):
    http, app, store, build_store, task = env
    _seed_build(build_store, task.task_id)
    response = http.post(f"/api/review/build-callback/{task.task_id}", json=_payload())
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_wrong_token_is_401(env):
    http, app, store, build_store, task = env
    _seed_build(build_store, task.task_id)
    response = http.post(_url(task.task_id, "not-a-real-token"), json=_payload())
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_unknown_task_looks_the_same_as_bad_token(env):
    """任务不存在不能被区分出来，否则就成了任务枚举接口。"""
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    response = http.post(_url("no-such-task", token), json=_payload())
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_replayed_callback_is_401(env):
    """对方只投递一次；重复投递（重放）一律当无效。"""
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    assert http.post(_url(task.task_id, token), json=_payload()).status_code == 200

    replay = http.post(_url(task.task_id, token), json=_payload())
    assert replay.status_code == 401
    assert replay.json()["detail"] == UNAUTHORIZED
    # 第一次的结果没被第二次覆盖。
    assert build_store.get(task.task_id).status == "succeeded"


def test_payload_for_another_build_is_401(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    response = http.post(_url(task.task_id, token), json=_payload(id=999))
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED
    assert build_store.get(task.task_id).result_received is False


# ---------- 400：载荷本身不合法 ----------


def test_non_terminal_status_is_400(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    response = http.post(_url(task.task_id, token), json=_payload(status="running"))
    assert response.status_code == 400
    assert build_store.get(task.task_id).result_received is False


def test_malformed_body_is_400(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    response = http.post(
        _url(task.task_id, token),
        content=b"not json",
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400


def test_oversized_body_is_400(env):
    http, app, store, build_store, task = env
    token = _seed_build(build_store, task.task_id)
    response = http.post(
        _url(task.task_id, token),
        content=b'{"pad":"' + b"x" * 20000 + b'"}',
        headers={"Content-Type": "application/json"},
    )
    assert response.status_code == 400
