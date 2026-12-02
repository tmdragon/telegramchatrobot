"""对外 KEY 查询接口(/api/v1)的测试。

外部系统拿 KEY 直接查单个项目的详细信息：
项目名称 / 开关服地址 / ADJUST KEY / 包名 / B 入口名称。
"""
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Project
from src.web.app import create_app
from src.web.cache import ProjectCache

API_KEY = "test-secret-key"


def _app(api_key=API_KEY):
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    cfg.public_api_key = api_key
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock(), bot_service=None)
    cache = ProjectCache()
    app.state.cache = cache
    return TestClient(app), cache


def _project(pid="WW-001"):
    return Project(
        project_id=pid,
        project_name="塔防",
        package_name="com.gggame.towerup",
        open_service_url="https://example.com/activate",
        adjust_key="tk_abc123",
        b_entry_name="B-Entry-Default",
    )


# ===== 鉴权 =====

def test_missing_api_key_returns_401():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get("/api/v1/projects/WW-001")
    assert r.status_code == 401
    assert r.json()["detail"] == "missing api key"


def test_invalid_api_key_returns_401():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(
        "/api/v1/projects/WW-001",
        headers={"Authorization": "Bearer wrong-key"},
    )
    assert r.status_code == 401
    assert r.json()["detail"] == "invalid api key"


def test_api_is_not_exposed_when_no_key_configured():
    """没配 public_api_key → 整套路由不注册(外部访问不到,而不是裸奔)。"""
    client, cache = _app(api_key="")
    cache.replace([_project()])
    r = client.get("/api/v1/projects/WW-001")
    assert r.status_code == 404
    assert r.json()["detail"] != "project not found"


# ===== 三种带 KEY 的方式 =====

def test_bearer_token_returns_project_fields():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(
        "/api/v1/projects/WW-001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["project_id"] == "WW-001"
    assert body["project_name"] == "塔防"
    assert body["open_service_url"] == "https://example.com/activate"
    assert body["adjust_key"] == "tk_abc123"
    assert body["package_name"] == "com.gggame.towerup"
    assert body["b_entry_name"] == "B-Entry-Default"


def test_x_api_key_header_is_accepted():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(
        "/api/v1/projects/WW-001",
        headers={"X-API-Key": API_KEY},
    )
    assert r.status_code == 200
    assert r.json()["project_id"] == "WW-001"


def test_query_param_key_is_accepted():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(f"/api/v1/projects/WW-001?key={API_KEY}")
    assert r.status_code == 200
    assert r.json()["project_id"] == "WW-001"


# ===== 业务行为 =====

def test_project_lookup_is_case_insensitive():
    """完整项目编号匹配时忽略大小写,响应保留表里的原始编号。"""
    client, cache = _app()
    cache.replace([_project("WW-001")])
    r = client.get(
        "/api/v1/projects/ww-001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 200
    assert r.json()["project_id"] == "WW-001"


def test_project_lookup_falls_back_to_unique_partial_match():
    """无完整编号命中时,编号片段唯一命中项目。"""
    client, cache = _app()
    cache.replace([_project("WW-001")])
    r = client.get(
        "/api/v1/projects/001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 200
    assert r.json()["project_id"] == "WW-001"


def test_project_lookup_ambiguous_partial_match_returns_candidates():
    """编号片段命中多个项目时返回 409 和候选编号,不随意选一个。"""
    client, cache = _app()
    cache.replace([_project("WW-001"), _project("GW-001")])
    r = client.get(
        "/api/v1/projects/001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 409
    assert r.json()["detail"] == {
        "message": "ambiguous project_id",
        "candidates": ["GW-001", "WW-001"],
    }


def test_unknown_project_returns_404():
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(
        "/api/v1/projects/WW-NOPE",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 404
    assert r.json()["detail"] == "project not found"


def test_empty_cache_returns_503():
    client, cache = _app()
    cache.replace([])
    r = client.get(
        "/api/v1/projects/WW-001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 503
    assert r.json()["detail"] == "cache not ready"


def test_missing_fields_are_null():
    """表里没填的字段返回 null(不是空串,不是省略)。"""
    client, cache = _app()
    cache.replace([Project(project_id="WW-002", project_name="空项目")])
    r = client.get(
        "/api/v1/projects/WW-002",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["open_service_url"] is None
    assert body["adjust_key"] is None
    assert body["package_name"] is None
    assert body["b_entry_name"] is None


def test_response_does_not_leak_internal_fields():
    """对外只给约定的字段,状态/群/支付等内部信息不外泄。"""
    client, cache = _app()
    cache.replace([_project()])
    r = client.get(
        "/api/v1/projects/WW-001",
        headers={"Authorization": f"Bearer {API_KEY}"},
    )
    assert r.status_code == 200
    body = r.json()
    assert set(body.keys()) == {
        "project_id", "project_name", "open_service_url",
        "adjust_key", "package_name", "b_entry_name",
    }
