"""项目改号：API 集成测试。

用真实 SheetRepo / MappingRepo + 假 gspread client（内存表），
只有 HTTP 层是真实实现 —— 扫表、写表、回滚走的都是生产代码。
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.config import SpreadsheetConfig
from src.sheets.mapping_repo import MappingRepo
from src.sheets.repo import SheetRepo
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.refresher import BackgroundRefresher

MAPPING_HEADERS = ["项目编号", "群 chat_id", "备注", "是否启用", "上次播报时间"]


class _FakeCell:
    def __init__(self, row, col, value):
        self.row = row
        self.col = col
        self.value = value


class _FakeSheet:
    """模拟 gspread.Worksheet（内存表）。"""

    def __init__(self, title: str, rows: list[list]):
        self.title = title
        self._rows = [list(r) for r in rows]
        # 这些 (row, col) 写入时抛错 —— 用来测回滚
        self.fail_writes: set[tuple[int, int]] = set()

    def get_all_values(self):
        return [list(r) for r in self._rows]

    def row_values(self, n: int):
        return list(self._rows[n - 1])

    def append_row(self, row_data, **kwargs):
        self._rows.append(list(row_data))

    def cell(self, row: int, col: int):
        r = self._rows[row - 1] if row - 1 < len(self._rows) else []
        value = r[col - 1] if col - 1 < len(r) else ""
        return _FakeCell(row, col, value)

    def update_cell(self, row: int, col: int, value) -> None:
        if (row, col) in self.fail_writes:
            raise RuntimeError(f"fake write failure at {row},{col}")
        while len(self._rows) < row:
            self._rows.append([])
        target = self._rows[row - 1]
        while len(target) < col:
            target.append("")
        target[col - 1] = value


class _FakeSpreadsheet:
    def __init__(self, sheet: _FakeSheet):
        self._sheet = sheet

    def worksheet(self, title):
        return self._sheet


class _FakeClient:
    """假 gspread client：按 ID / 按名字两种方式都能取到表。"""

    def __init__(self, by_key=None, by_name=None):
        self.by_key = by_key or {}
        self.by_name = by_name or {}

    def open_by_key(self, key):
        return _FakeSpreadsheet(self.by_key[key])

    def open(self, name):
        return _FakeSpreadsheet(self.by_name[name])


def _make_app(master_rows, mapping_rows, recon_rows=None):
    """搭一个带内存表的 app，返回 (client, app, cache, refresher, 表们)。"""
    master = _FakeSheet("工作表1", master_rows)
    mapping = _FakeSheet("项目群映射", [MAPPING_HEADERS] + mapping_rows)
    by_key = {"ss-master": master}
    by_name = {"项目群映射": mapping}
    recon = None
    if recon_rows is not None:
        recon = _FakeSheet("财务统计", recon_rows)
        by_key["ss-recon"] = recon

    client = _FakeClient(by_key=by_key, by_name=by_name)
    sheet_repo = SheetRepo(client)
    mapping_repo = MappingRepo(client)

    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = [SpreadsheetConfig(id="ss-master", name="工作表1", role="master")]
    if recon is not None:
        cfg.spreadsheets.append(
            SpreadsheetConfig(id="ss-recon", name="财务统计", role="reconciliation")
        )

    store = MagicMock()
    app = create_app(cfg, store, sheet_repo, mapping_repo, bot_service=None)
    cache = ProjectCache()
    app.state.cache = cache
    refresher = BackgroundRefresher(sheet_repo, mapping_repo, store, cfg, cache)
    app.state.refresher = refresher

    tables = {"master": master, "mapping": mapping}
    if recon is not None:
        tables["recon"] = recon
    return TestClient(app), cache, refresher, tables


MASTER_ROWS = [
    ["项目编号", "状态", "项目名称"],
    ["OLD-001", "已下单", "项目A"],
    ["OTHER-001", "制作中", "项目B"],
]
MAPPING_ROWS = [
    ["OLD-001", "-1001", "一群", "TRUE", ""],
    ["OTHER-001", "-1002", "二群", "TRUE", ""],
]


def _seed_cache(cache, refresher):
    """把项目放进 cache 和 refresher 的 _previous 快照。"""
    from src.models.project import Project
    from src.models.status import StatusCode

    p = Project(project_id="OLD-001", project_name="项目A", status=StatusCode.ORDERED)
    cache.replace([p])
    refresher._previous["OLD-001"] = p


def test_rename_updates_project_sheet():
    """改号后，主表里的编号格要变成新编号。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code == 200, r.text
    body = r.json()
    assert body["old_project_id"] == "OLD-001"
    assert body["new_project_id"] == "NEW-001"
    # 表里改了
    assert tables["master"].get_all_values()[1][0] == "NEW-001"
    # 其它行没动
    assert tables["master"].get_all_values()[2][0] == "OTHER-001"


def test_rename_updates_mapping_table():
    """映射表的 A 列要跟着改 —— 群↔项目关联就是这张表的行。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code == 200, r.text
    rows = tables["mapping"].get_all_values()
    assert rows[1][0] == "NEW-001"
    # chat_id / 备注不能被碰
    assert rows[1][1] == "-1001"
    assert rows[1][2] == "一群"
    assert rows[2][0] == "OTHER-001"


def test_rename_updates_reconciliation_sheet():
    """对账表 B 列（编号）要跟着改。"""
    recon_rows = [
        ["", "编号", "", "金额"],
        ["", "OLD-001", "", "100"],
    ]
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS, recon_rows)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code == 200, r.text
    assert tables["recon"].get_all_values()[1][1] == "NEW-001"
    # 金额不能被碰
    assert tables["recon"].get_all_values()[1][3] == "100"


def test_rename_syncs_cache_key():
    """cache 的 key 要换 —— 否则改完号项目从界面上消失了。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert cache.get("OLD-001") is None
    assert cache.get("NEW-001") is not None
    assert cache.get("NEW-001").project_id == "NEW-001"


def test_rename_syncs_refresher_previous_snapshot():
    """_previous 快照的 key 要换 —— 不同步的话下次 refresh 会多播报一次。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert "OLD-001" not in refresher._previous
    assert "NEW-001" in refresher._previous


def test_rename_warns_when_platform_changes():
    """编号里的 'IOS' 变了 → 平台切换，要提示（商店监测方式跟着变）。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "IOS-NEW-001"})

    assert r.status_code == 200, r.text
    warnings = " ".join(r.json()["warnings"])
    assert "iOS" in warnings
    assert cache.get("IOS-NEW-001").platform == "ios"


def test_rename_warns_about_dwell_time_and_broadcast_history():
    """SQLite 不迁移 → 停留时长归零 + 播报去重失效，要明确告知。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    warnings = " ".join(r.json()["warnings"])
    assert "停留" in warnings
    assert "播报" in warnings


def test_rename_rejects_conflicting_new_id():
    """新编号已被别的项目占用 → 409，且不改动任何表。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "OTHER-001"})

    assert r.status_code == 409
    assert tables["master"].get_all_values()[1][0] == "OLD-001"
    assert tables["mapping"].get_all_values()[1][0] == "OLD-001"


def test_rename_rejects_new_id_with_whitespace():
    """新编号带空白 → 400。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW 001"})

    assert r.status_code == 400
    assert tables["master"].get_all_values()[1][0] == "OLD-001"


def test_rename_rejects_same_id():
    """新编号等于旧编号 → 400。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "OLD-001"})

    assert r.status_code == 400


def test_rename_unknown_project_returns_404():
    """项目不在 cache 里 → 404。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)

    r = client.put("/api/projects/NOPE-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code == 404


def test_rename_rolls_back_when_write_fails():
    """写到一半失败 → 已写的格要改回旧编号，不能留半改状态。"""
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)
    # 让主表第 2 行第 1 列写失败
    tables["master"].fail_writes.add((2, 1))

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code >= 500
    # 表里还是旧编号（没改成一半）
    assert tables["master"].get_all_values()[1][0] == "OLD-001"
    assert tables["mapping"].get_all_values()[1][0] == "OLD-001"
    # 内存态也不能变
    assert cache.get("OLD-001") is not None
    assert cache.get("NEW-001") is None


def test_rename_rolls_back_sheet_write_when_later_write_fails():
    """主表已改成功、映射表写失败 → 主表那一格要改回旧编号。

    这是真正考验回滚的路径：失败发生在第一步之后。
    """
    client, cache, refresher, tables = _make_app(MASTER_ROWS, MAPPING_ROWS)
    _seed_cache(cache, refresher)
    # 映射表第 2 行第 1 列写失败（映射表是第二个写的目标）
    tables["mapping"].fail_writes.add((2, 1))

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code >= 500
    # 主表那格已经被改过 → 必须被回滚
    assert tables["master"].get_all_values()[1][0] == "OLD-001"
    assert tables["mapping"].get_all_values()[1][0] == "OLD-001"
    # 内存态不变
    assert cache.get("OLD-001") is not None
    assert cache.get("NEW-001") is None
    assert "OLD-001" in refresher._previous


def test_rename_rolls_back_partial_mapping_write():
    """映射表写到一半失败 → 已经改掉的那几行也要改回来。"""
    mapping_rows = [
        ["OLD-001", "-1001", "一群", "TRUE", ""],
        ["OLD-001", "-1003", "三群", "TRUE", ""],
        ["OTHER-001", "-1002", "二群", "TRUE", ""],
    ]
    client, cache, refresher, tables = _make_app(MASTER_ROWS, mapping_rows)
    _seed_cache(cache, refresher)
    # 第二行写失败 → 第一行已经改掉了
    tables["mapping"].fail_writes.add((3, 1))

    r = client.put("/api/projects/OLD-001/project-id", json={"new_project_id": "NEW-001"})

    assert r.status_code >= 500
    rows = tables["mapping"].get_all_values()
    assert rows[1][0] == "OLD-001"
    assert rows[2][0] == "OLD-001"
    # 主表也回滚了
    assert tables["master"].get_all_values()[1][0] == "OLD-001"
