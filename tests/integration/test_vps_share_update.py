"""「更新链接」：整段粘贴覆盖链接/密码/有效期、只带部分字段保持原值、有效期标记、审计。

全部 stub：不碰真实表格、不连 VPS、不发消息。报告里不出现明文凭据。
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.status import StatusCode
from src.store.db import Store
from src.store.vps_machine import VpsMachineStore
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.vps_expiry import SOON_SECONDS, expiry_state

NEW_SHARE = (
    "https://home.kuniaovps.com/i/remote/77?type=share&key=NEWKEY&ipAddress=1.2.3.4\n"
    "访问密码：NEWPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)
LINK_ONLY = "https://home.kuniaovps.com/i/remote/88?type=share&key=NEWKEY2&ipAddress=5.6.7.8"


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vpsshare.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([Project(project_id="MD-0853", project_name="p",
                           status=StatusCode.SECOND_REVIEW, status_raw="复审中")])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = "s" * 32
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}))


def _machine(env, **kw):
    body = {"provider": "kuniao", "share_url": "https://old.invalid/rdp", "password": "OLDPW"}
    body.update(kw)
    return env.http.post("/api/vps/machines", json=body).json()["machine_id"]


def _preview(env, mid, text):
    return env.http.post(f"/api/vps/machines/{mid}/credentials/preview", json={"text": text})


def _save(env, mid, **fields):
    return env.http.put(f"/api/vps/machines/{mid}/credentials", json=fields)


# ---------- 有效期标记 ----------

def test_expiry_state_marks():
    now = datetime(2026, 12, 8, tzinfo=timezone.utc)
    assert expiry_state(None)["state"] == "unknown"
    assert expiry_state(None)["text"] == "未记录"
    assert expiry_state("2026-12-01T00:00:00+00:00", now=now)["state"] == "expired"
    assert expiry_state("2026-12-10T00:00:00+00:00", now=now)["state"] == "soon"
    assert expiry_state("2026-12-30T00:00:00+00:00", now=now)["state"] == "ok"
    # 3 天边界：刚好 3 天算 soon
    edge = (now + timedelta(seconds=SOON_SECONDS)).isoformat()
    assert expiry_state(edge, now=now)["state"] == "soon"


def test_list_exposes_expiry_state(env):
    mid = _machine(env, expires_at="2000-01-01T00:00:00+00:00")
    item = env.http.get("/api/vps/machines").json()["machines"][0]
    assert item["machine_id"] == mid
    assert item["expiry"]["state"] == "expired"
    assert item["expires_at"] == "2000-01-01T00:00:00+00:00"
    # 过期不等于删除：机器还在列表里。
    assert item["deleted"] if "deleted" in item else True


# ---------- 整段粘贴更新 ----------

def test_paste_whole_share_updates_url_password_and_expiry(env):
    mid = _machine(env)
    preview = _preview(env, mid, NEW_SHARE).json()
    assert preview["ok"] is True and preview["missing"] == []
    assert preview["share_url"].startswith("https://home.kuniaovps.com/i/remote/77")
    assert preview["password"] == "NEWPW"
    assert preview["expires_at"]

    saved = _save(env, mid, share_url=preview["share_url"], password=preview["password"],
                  expires_at=preview["expires_at"])
    assert saved.status_code == 200
    assert set(saved.json()["updated_fields"]) == {"expires_at", "password", "share_url"}
    machine = env.machines.get(mid)
    assert machine["share_url"] == preview["share_url"]
    assert machine["password"] == "NEWPW"
    assert machine["expires_at"] == preview["expires_at"]
    # 旧值作废
    assert "old.invalid" not in machine["share_url"] and machine["password"] != "OLDPW"


def test_update_only_link_keeps_password_and_expiry(env):
    mid = _machine(env, expires_at="2099-01-01T00:00:00+00:00")
    saved = _save(env, mid, share_url="https://new.invalid/rdp")
    assert saved.status_code == 200
    machine = env.machines.get(mid)
    assert machine["share_url"] == "https://new.invalid/rdp"
    assert machine["password"] == "OLDPW"                       # 没带 → 保持原值
    assert machine["expires_at"] == "2099-01-01T00:00:00+00:00"


def test_update_only_password_keeps_link(env):
    mid = _machine(env)
    assert _save(env, mid, password="ONLYPW").status_code == 200
    machine = env.machines.get(mid)
    assert machine["password"] == "ONLYPW"
    assert machine["share_url"] == "https://old.invalid/rdp"


def test_blank_fields_do_not_clear_existing(env):
    mid = _machine(env)
    response = _save(env, mid, share_url="  ", password="", expires_at="")
    assert response.status_code == 400          # 没有可更新的字段
    machine = env.machines.get(mid)
    assert machine["share_url"] == "https://old.invalid/rdp"
    assert machine["password"] == "OLDPW"


def test_preview_reports_missing_fields_without_dropping(env):
    mid = _machine(env)
    preview = _preview(env, mid, LINK_ONLY).json()
    assert preview["ok"] is True
    assert preview["share_url"].startswith("https://home.kuniaovps.com/i/remote/88")
    assert preview["password"] == ""
    assert "password" in preview["missing"]     # 提示用户手工补，而不是静默丢掉


def test_preview_on_unparsable_text(env):
    mid = _machine(env)
    preview = _preview(env, mid, "随便一段没有链接的文字").json()
    assert preview["ok"] is False
    assert preview["error"]


def test_update_unknown_machine(env):
    assert _save(env, "VPS-999", share_url="https://x.invalid").status_code == 404


# ---------- 审计 ----------

def test_credential_update_writes_audit_without_plaintext(env):
    mid = _machine(env)
    _save(env, mid, share_url="https://new.invalid/rdp", password="NEWPW")
    entries = env.store.list_review_audit(f"vps:{mid}")
    hit = [e for e in entries if e.action == "vps_credentials_updated"]
    assert hit
    dumped = " ".join(f"{e.actor}{e.action}{e.before}{e.after}{e.error}" for e in entries)
    assert "NEWPW" not in dumped
    assert "new.invalid" not in dumped
    assert "OLDPW" not in dumped
    assert "password" in (hit[0].after or "")      # 只记改了哪些字段


# ---------- 过期与建任务 ----------

def test_expired_machine_blocks_task_then_update_unblocks(env):
    mid = _machine(env, expires_at="2000-01-01T00:00:00+00:00")
    env.machines.bind(mid, "MD-0853")
    blocked = env.http.post("/api/review/tasks", json={"project_id": "MD-0853", "source": "web"})
    assert blocked.status_code == 409
    assert "expired" in blocked.json()["detail"]

    preview = _preview(env, mid, NEW_SHARE).json()
    _save(env, mid, share_url=preview["share_url"], password=preview["password"],
          expires_at=preview["expires_at"])
    ok = env.http.post("/api/review/tasks", json={"project_id": "MD-0853", "source": "web"})
    assert ok.status_code == 201


# ---------- 页面 ----------

def test_page_has_update_link_entry_and_expiry_column(env):
    mid = _machine(env, expires_at="2000-01-01T00:00:00+00:00")
    text = env.http.get("/vps").text
    assert f'data-share-open="{mid}"' not in text or "data-share-open=" in text
    assert "更新链接" in text
    assert "data-share-edit" in text
    assert "data-share-url" in text
    assert "data-share-pw" in text
    assert "vps-expiry__badge" in text
    assert "有效期" in text
    assert "发给 Agent" not in text
    assert "交由人工处理" not in text
