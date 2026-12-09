"""新建项目即播报（2026-12-09 线上事故：AAW-0385/0386 建完没播报）。

`POST /api/projects` 以前只写表 + 刷 cache，不进待播队列也不播报；新项目只能等
下一次 refresh 的 diff，如果那次正好是服务重启后的第一次 refresh，变化会被永久吞掉。
现在：带 mapping 建项目时，直接进待播队列并立刻播报。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.models.project import Project
from src.models.status import StatusCode
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue


class _RecordingBroadcast:
    def __init__(self):
        self.calls = 0
        self.seen: list[str] = []

    async def broadcast_pending_changes(self, refresher):
        self.calls += 1
        self.seen = [p.project_id for p in refresher.pending_changes.peek()]
        # 模拟真实实现：成功的出队
        for pid in list(self.seen):
            refresher.pending_changes.ack(pid)
        return {"sent": len(self.seen), "failed": 0}


class _Refresher:
    def __init__(self):
        self.pending_changes = ChangeQueue()
        self.noted: list[str] = []

    def note_status_change(self, project):
        self.noted.append(project.project_id)
        self.pending_changes.add(project)


def _client(tmp_path, *, with_mapping: bool):
    sheet_repo = MagicMock()
    sheet_repo.find_row_by_project_id.return_value = None
    new_p = Project(project_id="AAW-0385", project_name="新项目",
                    status=StatusCode.ORDERED, status_raw="已下单",
                    status_changed_at=datetime.now(timezone.utc), sheets=[])
    sheet_repo.fetch_all = MagicMock(return_value=[new_p])

    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = [MagicMock(id="ss1", name="项目主表", role="master")]
    cfg.get_spreadsheet_by_role = lambda role: None

    app = create_app(cfg, MagicMock(), sheet_repo, MagicMock(), bot_service=None)
    cache = ProjectCache()          # 建之前 cache 里没有这个项目（否则会 409）
    app.state.cache = cache
    app.state.broadcast_svc = _RecordingBroadcast()
    app.state.refresher = _Refresher()

    body = {"project_id": "AAW-0385", "project_name": "新项目"}
    if with_mapping:
        body["mapping"] = {"chat_id": -5441942922, "note": ""}
    return TestClient(app), body, app


def test_new_project_with_mapping_is_broadcast_immediately(tmp_path):
    client, body, app = _client(tmp_path, with_mapping=True)

    r = client.post("/api/projects", json=body)

    assert r.status_code == 200
    assert app.state.refresher.noted == ["AAW-0385"]        # 进了待播队列
    assert app.state.broadcast_svc.calls == 1                # 并且立刻播了
    assert app.state.broadcast_svc.seen == ["AAW-0385"]


def test_new_project_without_mapping_does_not_broadcast(tmp_path):
    client, body, app = _client(tmp_path, with_mapping=False)

    r = client.post("/api/projects", json=body)

    assert r.status_code == 200
    assert app.state.refresher.noted == []                  # 没有群可播，不进队列
    assert app.state.broadcast_svc.calls == 0
