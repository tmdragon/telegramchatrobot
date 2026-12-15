"""状态写回表格（src/web/status_writer.py）的单测。

用假的 sheet_repo / store，**不碰真实表格**。
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.models.project import Field, Project, SheetView
from src.models.status import ALIASES, StatusCode, normalize
from src.web.status_writer import (
    STATUS_CLIENT_REVIEW,
    STATUS_SECOND_REVIEW,
    set_project_status,
)

# 后台状态列下拉里的 13 个取值（以截图为准）。
DROPDOWN_VALUES = [
    "对方下单", "我方制作中", "对方验收中", "返工中", "等待AAB包", "等待提审",
    "提审中", "一审通过", "一审打回", "复审中", "我方重做中", "已发布", "已下架",
]


class FakeSheetRepo:
    def __init__(self, *, fail: bool = False, verify: str | None = None):
        self.fail = fail
        self.verify = verify
        self.calls: list[tuple] = []

    def update_cell(self, spreadsheet_id, sheet_name, row, col, new_value):
        self.calls.append((spreadsheet_id, sheet_name, row, col, new_value))
        if self.fail:
            raise RuntimeError("gspread boom")
        return self.verify if self.verify is not None else new_value


class FakeStore:
    def __init__(self):
        self.records: list[tuple] = []

    def record_status(self, project_id, status_code, detected_at):
        self.records.append((project_id, status_code, detected_at))


def _project(status_raw: str = "我方制作中", *, with_status_col: bool = True,
             spreadsheet_id: str = "ss-master") -> Project:
    fields = [Field(name="项目编号", value="PRJ-1", column_index=1, row_index=2,
                    recognized_as="project_id")]
    if with_status_col:
        fields.append(Field(name="状态", value=status_raw, column_index=3, row_index=2,
                            recognized_as="status"))
    # 真实 SheetRepo 会把状态列同时填进 status / status_raw，这里照做。
    return Project(
        project_id="PRJ-1",
        project_name="Test",
        status=normalize(status_raw) if with_status_col else None,
        status_raw=status_raw if with_status_col else None,
        sheets=[SheetView(spreadsheet_id=spreadsheet_id, sheet_name="工作表1",
                          fields=fields, fetched_at=datetime.now(timezone.utc))],
    )


class FakeCache:
    def __init__(self, project):
        self._p = project
        self.updates: list[tuple] = []

    def get(self, project_id):
        return self._p if project_id == self._p.project_id else None

    def update_field_value(self, project_id, spreadsheet_name, sheet_name, row, col, new_value):
        self.updates.append((project_id, spreadsheet_name, sheet_name, row, col, new_value))
        for sv in self._p.sheets:
            for f in sv.fields:
                if f.row_index == row and f.column_index == col:
                    f.value = new_value
        return None


def _app(project=None, *, repo=None, store=None, cfg=None):
    project = project if project is not None else _project()
    return SimpleNamespace(state=SimpleNamespace(
        cache=FakeCache(project),
        sheet_repo=repo if repo is not None else FakeSheetRepo(),
        store=store if store is not None else FakeStore(),
        cfg=cfg,
    ))


# ---------- 状态列取值 ----------

def test_dropdown_values_match_status_enum():
    """下拉 13 个取值必须各自归一到不同的 StatusCode，且覆盖全部枚举。"""
    codes = [normalize(v) for v in DROPDOWN_VALUES]
    assert all(code is not None for code in codes)
    assert len(set(codes)) == len(DROPDOWN_VALUES) == 13
    assert set(codes) == set(StatusCode)


def test_written_values_are_dropdown_values():
    assert STATUS_CLIENT_REVIEW in DROPDOWN_VALUES
    assert STATUS_SECOND_REVIEW in DROPDOWN_VALUES
    assert normalize(STATUS_CLIENT_REVIEW) is StatusCode.CLIENT_REVIEW
    assert normalize(STATUS_SECOND_REVIEW) is StatusCode.SECOND_REVIEW


# ---------- 正常写入 ----------

@pytest.mark.asyncio
async def test_writes_status_cell_and_syncs_cache():
    repo = FakeSheetRepo()
    store = FakeStore()
    app = _app(repo=repo, store=store)

    result = await set_project_status(
        app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="notify-api"
    )

    assert result.ok is True and result.written is True and result.skipped is False
    assert repo.calls == [("ss-master", "工作表1", 2, 3, "对方验收中")]
    project = app.state.cache.get("PRJ-1")
    assert project.status is StatusCode.CLIENT_REVIEW
    assert project.status_raw == "对方验收中"
    assert project.status_changed_at is not None
    assert store.records[0][0] == "PRJ-1"
    assert store.records[0][1] == "CLIENT_REVIEW"


@pytest.mark.asyncio
async def test_skips_when_already_at_target():
    repo = FakeSheetRepo()
    app = _app(_project("复审中"), repo=repo)

    result = await set_project_status(
        app, "PRJ-1", value=STATUS_SECOND_REVIEW, actor="review-worker"
    )

    assert result.ok is True and result.skipped is True and result.written is False
    assert repo.calls == []  # 不重复写，省写配额


@pytest.mark.asyncio
async def test_prefers_master_spreadsheet():
    project = _project("我方制作中", spreadsheet_id="ss-other")
    project.sheets.append(SheetView(
        spreadsheet_id="ss-master", sheet_name="主表",
        fields=[Field(name="状态", value="我方制作中", column_index=2, row_index=5,
                      recognized_as="status")],
        fetched_at=datetime.now(timezone.utc),
    ))
    repo = FakeSheetRepo()
    cfg = SimpleNamespace(spreadsheets=[SimpleNamespace(id="ss-master", name="主表")])
    app = _app(project, repo=repo, cfg=cfg)

    await set_project_status(app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="notify-api")

    assert repo.calls == [("ss-master", "主表", 5, 2, "对方验收中")]


# ---------- 失败路径：一律不抛 ----------

@pytest.mark.asyncio
async def test_sheet_write_failure_is_reported_not_raised():
    app = _app(repo=FakeSheetRepo(fail=True))

    result = await set_project_status(
        app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="notify-api"
    )

    assert result.ok is False and result.written is False
    assert "boom" in (result.error or "")
    # cache 没被改：写失败不能留下"看起来改了"的假象。
    assert app.state.cache.get("PRJ-1").status_raw == "我方制作中"


@pytest.mark.asyncio
async def test_missing_project_missing_column_missing_repo():
    app = _app()
    result = await set_project_status(app, "NOPE", value=STATUS_CLIENT_REVIEW, actor="x")
    assert result.ok is False and "快照" in (result.error or "")

    app = _app(_project(with_status_col=False))
    result = await set_project_status(app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="x")
    assert result.ok is False and "状态列" in (result.error or "")

    app = _app()
    app.state.sheet_repo = None
    result = await set_project_status(app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="x")
    assert result.ok is False and "sheet_repo" in (result.error or "")


@pytest.mark.asyncio
async def test_unknown_target_value_is_rejected():
    repo = FakeSheetRepo()
    app = _app(repo=repo)
    result = await set_project_status(app, "PRJ-1", value="随便写个啥", actor="x")
    assert result.ok is False
    assert repo.calls == []


@pytest.mark.asyncio
async def test_store_failure_does_not_break_the_write():
    class BoomStore:
        def record_status(self, *a, **kw):
            raise RuntimeError("sqlite locked")

    app = _app(store=BoomStore())
    result = await set_project_status(
        app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="notify-api"
    )
    assert result.ok is False and "sqlite" in (result.error or "")


@pytest.mark.asyncio
async def test_write_verification_failure_is_reported():
    """写后重读不一致：真实 update_cell 会抛 WriteVerificationError → 失败且不动 cache。"""
    from src.sheets.repo import WriteVerificationError

    class MismatchRepo(FakeSheetRepo):
        def update_cell(self, spreadsheet_id, sheet_name, row, col, new_value):
            self.calls.append((spreadsheet_id, sheet_name, row, col, new_value))
            raise WriteVerificationError("wrote 对方验收中, read 别的值")

    app = _app(repo=MismatchRepo())
    result = await set_project_status(
        app, "PRJ-1", value=STATUS_CLIENT_REVIEW, actor="notify-api"
    )

    assert result.ok is False
    assert "read" in (result.error or "")
    assert app.state.cache.get("PRJ-1").status_raw == "我方制作中"


def test_alias_table_covers_dropdown():
    """下拉取值必须在别名表里（否则 normalize 认不出来，写回去也没法归一）。"""
    for value in DROPDOWN_VALUES:
        assert any(value in aliases for aliases in ALIASES.values()), value
