"""通知接口(/api/v1/notify/project)的 API 测试。

覆盖：鉴权、必填校验、匹配规则、发送目标、去重、错误码。
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from fastapi.testclient import TestClient

from src.models.project import Mapping, Project
from src.store.notify_log import NotifyLog
from src.web.app import create_app
from src.web.cache import ProjectCache

NOTIFY_KEY = "notify-secret-key"


def _app(tmp_path: Path, *, key=NOTIFY_KEY, bot=None, mappings=None, projects=None):
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    cfg.public_api_key = ""
    cfg.notify_api_key = key
    cfg.notify_dedup_window_seconds = 600
    store = MagicMock()
    store.db_path = tmp_path / "notify.db"
    app = create_app(cfg, store, MagicMock(), MagicMock(), bot_service=bot,
                     notify_log=NotifyLog(store.db_path))
    cache = ProjectCache()
    cache.replace(projects if projects is not None else [
        Project(project_id="WW-001", project_name="塔防",
                package_name="com.gggame.towerup", adjust_key="tk_abc123"),
        Project(project_id="WW-002", project_name="拼图",
                package_name="com.gggame.puzzle", adjust_key="tk_zzz"),
    ])
    app.state.cache = cache
    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(
        return_value=mappings if mappings is not None else [
            Mapping(project_id="WW-001", chat_id="-100111", enabled=True),
        ]
    )
    app.state.mapping_repo = mapping_repo
    return TestClient(app), app


def _bot():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    return bot


# ===== 鉴权 =====

def test_missing_key_returns_401(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"})
    assert r.status_code == 401
    assert r.json()["detail"] == "missing api key"


def test_invalid_key_returns_401(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": "Bearer wrong"})
    assert r.status_code == 401
    assert r.json()["detail"] == "invalid api key"


def test_route_not_registered_without_key(tmp_path):
    client, _ = _app(tmp_path, key="", bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"})
    assert r.status_code == 404


def test_x_api_key_header_accepted(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"X-API-Key": NOTIFY_KEY})
    assert r.status_code == 200


# ===== 必填校验 =====

def test_apk_url_required(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 422  # pydantic 缺必填字段


def test_blank_apk_url_returns_400(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "   "},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 400


def test_identifier_required(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 400


# ===== 匹配 =====

def test_unknown_project_returns_404(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "ZZZ-9",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 404
    assert r.json()["detail"] == "project not found"


def test_ambiguous_project_returns_409_with_candidates(tmp_path):
    client, _ = _app(tmp_path, bot=_bot())
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-00",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail["message"] == "ambiguous project"
    assert detail["candidates"] == ["WW-001", "WW-002"]


def test_package_name_match_works(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot, mappings=[
        Mapping(project_id="WW-002", chat_id="-100222", enabled=True),
    ])
    r = client.post("/api/v1/notify/project",
                     json={"package_name": "com.gggame.puzzle",
                           "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 200
    assert r.json()["project_id"] == "WW-002"
    assert r.json()["matched_by"] == "package_name_exact"


def test_project_without_group_returns_404(tmp_path):
    client, _ = _app(tmp_path, bot=_bot(), mappings=[
        Mapping(project_id="OTHER", chat_id="-100999", enabled=True),
    ])
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 404
    assert "customer group" in r.json()["detail"]


def test_disabled_mapping_is_skipped(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot, mappings=[
        Mapping(project_id="WW-001", chat_id="-100111", enabled=False),
    ])
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 404


# ===== 发送 =====

def test_send_goes_to_project_group_with_all_fields(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    r = client.post("/api/v1/notify/project",
                     json={"project_id": "WW-001",
                           "apk_url": "https://cdn.example.com/app.apk",
                           "machine_configured": True},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["sent"] == 1
    assert body["chat_ids"] == ["-100111"]
    bot.send_message.assert_awaited_once()
    chat_id, text = bot.send_message.await_args.args
    assert chat_id == "-100111"
    assert "https://cdn.example.com/app.apk" in text
    assert "com.gggame.towerup" in text
    assert "塔防" in text
    assert "tk_abc123" in text          # AD 信息取自表里 ADJUST KEY
    assert "已完成" in text


def test_ad_info_can_be_overridden(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    r = client.post("/api/v1/notify/project",
                     json={"project_id": "WW-001",
                           "apk_url": "https://cdn.example.com/app.apk",
                           "ad_info": "override_key"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 200
    text = bot.send_message.await_args.args[1]
    assert "override_key" in text
    assert "tk_abc123" not in text


def test_multiple_groups_all_receive_message(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot, mappings=[
        Mapping(project_id="WW-001", chat_id="-100111", enabled=True),
        Mapping(project_id="WW-001", chat_id="-100222", enabled=True),
    ])
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 200
    assert r.json()["sent"] == 2
    assert bot.send_message.await_count == 2


def test_bot_failure_returns_502(tmp_path):
    bot = _bot()
    bot.send_message = AsyncMock(side_effect=RuntimeError("telegram down"))
    client, _ = _app(tmp_path, bot=bot)
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 502
    assert r.json()["detail"]["failed"] == 1


def test_503_when_bot_not_configured(tmp_path):
    client, _ = _app(tmp_path, bot=None)
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 503


def test_503_when_cache_empty(tmp_path):
    client, app = _app(tmp_path, bot=_bot(), projects=[])
    r = client.post("/api/v1/notify/project", json={"project_id": "WW-001",
                                                     "apk_url": "https://x/y.apk"},
                     headers={"Authorization": f"Bearer {NOTIFY_KEY}"})
    assert r.status_code == 503


# ===== 重复通知 =====

def test_same_notify_id_is_deduped(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    payload = {"project_id": "WW-001", "apk_url": "https://x/y.apk",
               "notify_id": "build-42"}
    headers = {"Authorization": f"Bearer {NOTIFY_KEY}"}
    r1 = client.post("/api/v1/notify/project", json=payload, headers=headers)
    r2 = client.post("/api/v1/notify/project", json=payload, headers=headers)
    assert r1.status_code == 200
    assert r1.json()["deduped"] is False
    assert r2.status_code == 200
    assert r2.json()["deduped"] is True
    assert r2.json()["sent"] == 0
    assert bot.send_message.await_count == 1


def test_identical_payload_without_notify_id_is_deduped(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    payload = {"project_id": "WW-001", "apk_url": "https://x/y.apk"}
    headers = {"Authorization": f"Bearer {NOTIFY_KEY}"}
    client.post("/api/v1/notify/project", json=payload, headers=headers)
    r2 = client.post("/api/v1/notify/project", json=payload, headers=headers)
    assert r2.json()["deduped"] is True
    assert bot.send_message.await_count == 1


def test_different_payload_is_not_deduped(tmp_path):
    bot = _bot()
    client, _ = _app(tmp_path, bot=bot)
    headers = {"Authorization": f"Bearer {NOTIFY_KEY}"}
    client.post("/api/v1/notify/project",
                json={"project_id": "WW-001", "apk_url": "https://x/a.apk"},
                headers=headers)
    r2 = client.post("/api/v1/notify/project",
                     json={"project_id": "WW-001", "apk_url": "https://x/b.apk"},
                     headers=headers)
    assert r2.json()["deduped"] is False
    assert bot.send_message.await_count == 2
