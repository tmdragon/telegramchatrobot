"""旧 vps_id 任务的回退路径：机器表里没有它时，只能退回读表格那一格。

2026-12-09 线上实测：MD-0851 那条失败任务的 vps_id 是机器表上线前的旧编号，
而表格里的 VPS 那一格现在只剩 3 个字符（解析不出分享链接）——重试必然失败，
报错必须把「为什么」和「怎么办」说清楚，而不是笼统一句「vps_info 不可用」。
"""
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.models.project import Field, Project, SheetView
from src.review.worker import ReviewWorker, WorkerError
from src.store.db import Store
from src.store.review_build import ReviewBuildStore
from src.store.vps_machine import VpsMachineStore
from src.web.cache import ProjectCache
from src.web.review_workflow import ReviewWorkflow

SECRET = "s" * 32
CALLBACK = "https://gplove.me"
CELL = (
    "https://home.kuniaovps.com/i/remote/36?type=share&key=K\n"
    "访问密码：PW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)


def _project(value: str) -> Project:
    return Project(
        project_id="PRJ-1", project_name="Test",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[Field(name="VPS虚拟机信息", value=value, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


def _worker(tmp_path, cell: str, *, machine_id: str | None = None):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    ReviewBuildStore(tmp_path / "review.db").init_schema()
    machines = VpsMachineStore(tmp_path / "review.db")
    machines.init_schema()
    if machine_id:
        machines.create(provider="kuniao", share_url="https://m.invalid", password="PW")
    cache = ProjectCache()
    cache.replace([_project(cell)])
    workflow = ReviewWorkflow(store, cache)
    worker = ReviewWorker(
        workflow=workflow, cache=cache, gp_packer_client=None,
        callback_base_url=CALLBACK, report_secret=SECRET,
        registry=None, builds=None, desktop_factory=None, machines=machines,
    )
    return worker


def _task(vps_id: str):
    return SimpleNamespace(task_id="t1", project_id="PRJ-1", vps_id=vps_id)


def test_legacy_vps_id_with_empty_cell_says_why_and_what_to_do(tmp_path):
    worker = _worker(tmp_path, "   ")
    with pytest.raises(WorkerError) as exc:
        worker._resolve_access(_task("vps-796bdc4d9a1347a19cb407ae"))
    message = str(exc.value)
    assert "旧编号" in message
    assert "表格里那一格现在是空的" in message
    assert "重新建任务" in message


def test_legacy_vps_id_with_unparsable_cell_says_why_and_what_to_do(tmp_path):
    worker = _worker(tmp_path, "无")
    with pytest.raises(WorkerError) as exc:
        worker._resolve_access(_task("vps-1a4f54904594b41a4f8a872c"))
    message = str(exc.value)
    assert "旧编号" in message
    assert "已不可用" in message
    assert "重新建任务" in message


def test_legacy_vps_id_still_falls_back_to_a_usable_cell(tmp_path):
    worker = _worker(tmp_path, CELL)
    access = worker._resolve_access(_task("vps-796bdc4d9a1347a19cb407ae"))
    assert access.url.startswith("https://home.kuniaovps.com/")
    assert access.password == "PW"


def test_machine_table_still_wins_over_the_sheet_cell(tmp_path):
    worker = _worker(tmp_path, CELL, machine_id="VPS-001")
    access = worker._resolve_access(_task("VPS-001"))
    assert access.url == "https://m.invalid"      # 机器表是唯一来源
