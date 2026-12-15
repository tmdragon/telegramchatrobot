"""输入法前置检查的回传接口（/api/review/vps-ime-check、/api/review/vps-ime-remove）。

和 canary / report 一样公网可达（nginx 放行 ``/api/review/vps-``），所以重点测鉴权与留痕：
令牌无效、已用过、任务不存在必须回同一句文案；收到的语言列表与输入法 TIP 要落进 ``review_audit``。
"""
import asyncio
from datetime import datetime, timezone
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.review.vps_report import KIND_IME_CHECK, KIND_IME_REMOVE, mint_token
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


def test_check_delivers_langs_and_tips_and_leaves_an_audit_trail(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_IME_CHECK)
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    response = http.post(
        f"/api/review/vps-ime-check/{task.task_id}",
        headers=_header(token),
        data={"langs": "en-US", "tips": "00000409"},
    )
    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert asyncio.run(registry.wait(task.task_id, KIND_IME_CHECK, 1)) == {
        "langs": "en-US", "tips": "00000409",
    }

    entries = [e for e in store.list_review_audit(task.task_id)
               if e.action == "vps_ime_check_received"]
    assert len(entries) == 1
    assert entries[0].after == "en-US"
    assert entries[0].before == "00000409"      # 输入法 TIP 也留痕
    assert entries[0].error is None


def test_third_party_ime_tip_is_recorded(env):
    """第三方输入法（搜狗等）不在语言列表里，靠 TIP 留痕才查得到。"""
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    http.post(
        f"/api/review/vps-ime-check/{task.task_id}",
        headers=_header(token),
        data={"langs": "en-US", "tips": "E0200804"},
    )
    entries = [e for e in store.list_review_audit(task.task_id)
               if e.action == "vps_ime_check_received"]
    assert entries[0].before == "E0200804"


def test_remove_receipt_records_the_list_after_removal(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_IME_REMOVE)
    token = mint_token(SECRET, task.task_id, KIND_IME_REMOVE)
    response = http.post(
        f"/api/review/vps-ime-remove/{task.task_id}",
        headers=_header(token),
        data={"langs": "en-US", "tips": "00000409", "removed": "1"},
    )
    assert response.status_code == 200
    assert asyncio.run(registry.wait(task.task_id, KIND_IME_REMOVE, 1)) == {
        "langs": "en-US", "tips": "00000409", "removed": "1",
    }
    assert any(e.action == "vps_ime_remove_received"
               for e in store.list_review_audit(task.task_id))


def test_vps_side_error_is_delivered_and_audited(env):
    http, app, store, task = env
    registry = app.state.vps_report_registry
    registry.expect(task.task_id, KIND_IME_CHECK)
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    response = http.post(
        f"/api/review/vps-ime-check/{task.task_id}",
        headers=_header(token),
        data={"error": "ime_check_failed"},
    )
    assert response.status_code == 200
    assert asyncio.run(registry.wait(task.task_id, KIND_IME_CHECK, 1)) == {
        "error": "ime_check_failed",
    }
    entries = [e for e in store.list_review_audit(task.task_id)
               if e.action == "vps_ime_check_received"]
    assert entries[0].error == "ime_check_failed"


def test_missing_langs_is_rejected(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    response = http.post(
        f"/api/review/vps-ime-check/{task.task_id}", headers=_header(token), data={}
    )
    assert response.status_code == 400


def test_check_token_cannot_be_used_on_the_remove_route(env):
    """两种 kind 的令牌不能串用：否则检查的回执会被当成「已移除」的确认。"""
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    response = http.post(
        f"/api/review/vps-ime-remove/{task.task_id}",
        headers=_header(token), data={"langs": "en-US"},
    )
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED


def test_token_is_single_use(env):
    http, app, store, task = env
    token = mint_token(SECRET, task.task_id, KIND_IME_CHECK)
    url = f"/api/review/vps-ime-check/{task.task_id}"
    assert http.post(url, headers=_header(token), data={"langs": "en-US"}).status_code == 200
    replay = http.post(url, headers=_header(token), data={"langs": "en-US"})
    assert replay.status_code == 401
    assert replay.json()["detail"] == UNAUTHORIZED


def test_unknown_task_looks_the_same_as_bad_token(env):
    http, app, store, task = env
    token = mint_token(SECRET, "no-such-task", KIND_IME_CHECK)
    response = http.post(
        "/api/review/vps-ime-check/no-such-task", headers=_header(token), data={"langs": "en-US"}
    )
    assert response.status_code == 401
    assert response.json()["detail"] == UNAUTHORIZED
