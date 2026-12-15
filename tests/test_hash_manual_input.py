"""详情页「hash值」列手工补录：写同一格、记审计、不播报、不改状态。

手工保存走的是详情页现有的写接口 PUT /api/projects/{id}/fields/{field_id}
（与状态内联编辑同一条路径、同一套鉴权），不新增写接口。
"""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from urllib.parse import quote

from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.models.status import StatusCode
from src.store.db import Store
from src.web.app import create_app

HASH_FIELD_ID = "ss1::项目主表::2::6"
JKS_FIELD_ID = "ss1::项目主表::2::7"


def _cfg():
    return SimpleNamespace(
        ui_bind="127.0.0.1",
        ui_port=8765,
        spreadsheets=[],
        public_api_key="",
        notify_api_key="",
        notify_dedup_window_seconds=600,
        review_api_key="",
        review_vps_report_secret="",
        review_callback_base_url="",
        display_timezone="Asia/Shanghai",
        telegram_bot_token="",
        google_service_account_json=None,
        review_worker_enabled=False,
    )


def _project(hash_value: str = "", hash_name: str = "HASH",
             recognized: str | None = "hash_value") -> Project:
    fetched = datetime(2026, 12, 14, 7, 0, tzinfo=timezone.utc)
    return Project(
        project_id="TOTO-9009",
        project_name="My Vimi Rummy",
        status=StatusCode.PUBLISHED,
        status_changed_at=fetched,
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[
                Field(name="项目编号", value="TOTO-9009", column_index=1, row_index=2,
                      recognized_as="project_id"),
                Field(name="状态", value="已上架", column_index=2, row_index=2,
                      recognized_as="status"),
                Field(name=hash_name, value=hash_value, column_index=6, row_index=2,
                      recognized_as=recognized),
                Field(name="jks_sha256", value="", column_index=7, row_index=2,
                      recognized_as=None),
            ],
            fetched_at=fetched,
        )],
    )


def _client(tmp_path, project):
    store = Store(tmp_path / "hash-manual.db")
    store.init_schema()
    sheet_repo = MagicMock()
    # 写后重读校验：桩直接回写入的值
    sheet_repo.update_cell.side_effect = lambda *args, **kwargs: args[-1]
    app = create_app(_cfg(), store, sheet_repo, MagicMock(), bot_service=None)
    app.state.cache.replace([project])
    return TestClient(app), app, sheet_repo, store


def _put(client, field_id: str, value: str):
    return client.put(
        f"/api/projects/TOTO-9009/fields/{quote(field_id, safe='')}",
        json={"new_value": value},
    )


def test_manual_hash_writes_same_cell_and_audits(tmp_path):
    client, app, sheet_repo, store = _client(tmp_path, _project())

    r = _put(client, HASH_FIELD_ID, "  AbC+/==  ")

    assert r.status_code == 200
    body = r.json()
    # 只去首尾空格、原样写入，不做格式拦截
    assert body["value"] == "AbC+/=="
    assert body["audit_written"] is True
    # 与自动回写（src/bot/hash_backfill.py）同一格：spreadsheet_id / sheet / row / col
    sheet_repo.update_cell.assert_called_once_with("ss1", "项目主表", 2, 6, "AbC+/==")
    # cache 同步，刷新页面仍是新值
    field = next(f for sv in app.state.cache.get("TOTO-9009").sheets for f in sv.fields
                 if f.name == "HASH")
    assert field.value == "AbC+/=="

    audits = store.list_review_audit("project:TOTO-9009")
    assert len(audits) == 1
    entry = audits[0]
    assert entry.action == "hash_manual_edit"
    assert entry.actor == "web"          # 详情页无登录时的现有口径
    assert entry.before == ""
    assert entry.after == "AbC+/=="
    assert entry.step_key == "项目主表!R2C6"


def test_manual_hash_does_not_broadcast_or_touch_status(tmp_path):
    client, app, sheet_repo, store = _client(tmp_path, _project())
    app.state.broadcast_svc = AsyncMock()
    app.state.refresher = MagicMock()
    before = app.state.cache.get("TOTO-9009").status

    r = _put(client, HASH_FIELD_ID, "manual-hash-1")

    assert r.status_code == 200
    body = r.json()
    assert body["status_changed"] is False
    assert body["broadcast_triggered"] is False
    assert app.state.cache.get("TOTO-9009").status == before
    # 播报 / 待播队列 / 状态历史一条都没碰
    assert not app.state.broadcast_svc.broadcast_project.called
    assert not app.state.broadcast_svc.broadcast_pending_changes.called
    assert not app.state.refresher.note_status_change.called


def test_manual_hash_by_header_name_without_recognized_as(tmp_path):
    """冷启动从快照 hydrate 出来的列没有 recognized_as → 按表头名兜底，同样记审计。"""
    client, app, sheet_repo, store = _client(
        tmp_path, _project(hash_name="hash值", recognized=None))

    r = _put(client, HASH_FIELD_ID, "from-old-server")

    assert r.status_code == 200
    sheet_repo.update_cell.assert_called_once_with("ss1", "项目主表", 2, 6, "from-old-server")
    assert [a.action for a in store.list_review_audit("project:TOTO-9009")] == ["hash_manual_edit"]


def test_manual_and_auto_write_the_same_cell(tmp_path):
    """手工保存与自动回写（src/bot/hash_backfill.write_hash_value）是同一格、同一个写入方法。"""
    import asyncio

    from src.bot.hash_backfill import write_hash_value

    auto_repo = MagicMock()
    auto_repo.update_cell.side_effect = lambda *args, **kwargs: args[-1]
    ok, reason = asyncio.run(write_hash_value(
        _project(), "AUTO-VALUE", sheet_repo=auto_repo, cache=None,
    ))
    assert ok and reason == ""
    auto_args = auto_repo.update_cell.call_args.args

    client, app, sheet_repo, store = _client(tmp_path, _project())
    assert _put(client, HASH_FIELD_ID, "MANUAL-VALUE").status_code == 200
    manual_args = sheet_repo.update_cell.call_args.args

    assert auto_args[:4] == manual_args[:4] == ("ss1", "项目主表", 2, 6)


def test_detail_page_hash_row_editable_other_derived_still_locked(tmp_path):
    client, app, sheet_repo, store = _client(tmp_path, _project())

    html = client.get("/project/TOTO-9009").text

    rows = html.split('<tr class="sheet-row"')
    hash_row = next(chunk for chunk in rows if 'data-field-id="ss1::项目主表::2::6"' in chunk)
    jks_row = next(chunk for chunk in rows if 'data-field-id="ss1::项目主表::2::7"' in chunk)
    assert 'data-manual-hash="true"' in hash_row
    assert "field-cell--editable" in hash_row
    assert "field-cell--locked" not in hash_row
    # 其它 gp_packer 派生字段照旧锁着
    assert "field-cell--locked" in jks_row
    assert "data-editable" not in jks_row


def test_detail_page_shows_sheet_value_after_manual_write(tmp_path):
    """表格里有值就显示表格的值（刚手工存进去的值要看得见）；表格为空才回落 gp 缓存。"""
    client, app, sheet_repo, store = _client(tmp_path, _project())
    store.upsert_gp_packer_hash("TOTO-9009", hash_key="FROM-GP-PACKER")

    def hash_row() -> str:
        html = client.get("/project/TOTO-9009").text
        return next(chunk for chunk in html.split('<tr class="sheet-row"')
                    if 'data-field-id="ss1::项目主表::2::6"' in chunk)

    # 表格这一格还是空的 → 回落显示 gp-packer 缓存（与改动前一致）
    assert "FROM-GP-PACKER" in hash_row()

    assert _put(client, HASH_FIELD_ID, "MANUAL-VALUE").status_code == 200
    row = hash_row()
    assert "MANUAL-VALUE" in row
    assert "FROM-GP-PACKER" not in row
