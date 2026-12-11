"""从「启动提审准备任务」页面创建的任务，会被后台 worker 自动领取并推进。

全部用 stub：不连真实 VPS、不发真实消息、不碰真实表格。

链路：页面表单 POST /api/review/tasks → 任务落库（waiting_human + 零步骤）→
worker 每分钟扫一次队列自动领取 → 开远程桌面（假）→ 下载校验（假回执）→ 停在人工上传。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.review.vps_report import KIND_CANARY, KIND_IME_CHECK, KIND_IME_REMOVE, KIND_REPORT
from src.review.worker import ReviewWorker
from src.store.db import Store
from src.web.app import create_app
from src.web.cache import ProjectCache

SECRET = "s" * 32
CALLBACK = "https://gplove.me"
VPS_CELL = (
    "https://host.invalid/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)
LINK = {
    "url": "https://packer.invalid/u/PRJ-1/aab?sig=SIGNATURE",
    "filename": "PRJ-1-release(7).aab",
    "size": 63690932,
    "sha256": "CB6345ADCD752597654F626E07BFB60EF0C14EBAD43C6E31EA95B9ECA980C351",
}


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
            fields=[Field(name="VPS虚拟机信息", value=VPS_CELL, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


class FakeGpPacker:
    async def get_public_link(self, appid, *, type_="aab"):
        return LINK


class FakeDesktop:
    def __init__(self, share_url, password, *, registry, task_id):
        self.share_url = share_url
        self.password = password
        self._registry = registry
        self._task_id = task_id
        self.commands: list[str] = []
        self.opened = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def open(self):
        self.opened = True

    async def ensure_console(self):
        return SimpleNamespace(navy_ratio=0.14, rect=(0, 0, 1600, 1024), console_point=(1, 1))

    async def type_command(self, text, delay=120):
        self.commands.append(text)

    async def press(self, key):
        if key != "Enter" or not self.commands:
            return
        command = self.commands[-1]
        if "/vps-ime-check/" in command:
            # 默认这台机器没有中文输入法：前置检查只读，什么都不改。
            self._registry.deliver(self._task_id, KIND_IME_CHECK, {"langs": "en-US"})
        elif "/vps-ime-remove/" in command:
            self._registry.deliver(self._task_id, KIND_IME_REMOVE,
                                   {"langs": "en-US", "removed": "1"})
        elif "/vps-canary/" in command:
            self._registry.deliver(self._task_id, KIND_CANARY, {"ok": True})
        elif "/vps-report/" in command:
            self._registry.deliver(
                self._task_id, KIND_REPORT, {"size": LINK["size"], "sha256": LINK["sha256"]}
            )


def _app(tmp_path):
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
    return app, store, cache


@pytest.mark.asyncio
async def test_task_created_from_the_page_is_auto_claimed_and_advances(tmp_path):
    app, store, cache = _app(tmp_path)
    http = TestClient(app, headers={"X-Review-API-Key": "correct-token"})

    # 页面表单就是这样提交的（form-encoded）。
    created = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    assert created.status_code == 201
    task = created.json()
    assert task["status"] == "waiting_human"
    assert store.list_review_steps(task["task_id"]) == []  # 零步骤 → 可领取

    desktops: list[FakeDesktop] = []
    registry = app.state.vps_report_registry

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=registry, task_id=task["task_id"])
        desktops.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=app.state.review_workflow,
        cache=cache,
        gp_packer_client=FakeGpPacker(),
        callback_base_url=CALLBACK,
        report_secret=SECRET,
        registry=registry,
        desktop_factory=factory,
    )

    # 没人把任务 ID 发给任何 Agent：worker 自己扫队列就领走了。
    assert await worker.run_once() is True

    steps = {s.step_key: s for s in app.state.review_workflow.list_steps(task["task_id"])}
    assert steps["resolve_inputs"].status == "succeeded"
    assert steps["open_remote_desktop"].status == "succeeded"
    assert steps["download_aab_on_vps"].status == "succeeded"
    assert steps["verify_sha256"].status == "succeeded"
    # 终点仍然是人工上传。
    assert steps["upload_to_play_console"].status == "blocked_human"
    assert app.state.review_workflow.get_task(task["task_id"]).status == "waiting_human"
    assert desktops and desktops[0].opened is True

    # 领过之后不会再被重复领取。
    assert await worker.run_once() is False


@pytest.mark.asyncio
async def test_second_click_reuses_the_queued_task(tmp_path):
    app, store, cache = _app(tmp_path)
    http = TestClient(app, headers={"X-Review-API-Key": "correct-token"})

    first = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    second = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})

    assert first.status_code == 201 and second.status_code == 201
    # 重复点「创建任务」不堆任务：还是同一条。
    assert second.json()["task_id"] == first.json()["task_id"]
    assert len(store.list_review_tasks("PRJ-1")) == 1


@pytest.mark.asyncio
async def test_task_created_while_one_is_running_is_queued_then_claimed(tmp_path):
    """在跑时创建 → 排队（不是 409）→ 前一条结束后被 worker 自动领取。"""
    app, store, cache = _app(tmp_path)
    http = TestClient(app, headers={"X-Review-API-Key": "correct-token"})
    workflow = app.state.review_workflow

    first = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    first_id = first.json()["task_id"]
    workflow.plan_steps(first_id, ["resolve_inputs"], "someone")
    workflow.transition_task(first_id, "running", "someone")

    queued = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})

    assert queued.status_code == 201          # 不再 409
    body = queued.json()
    queued_id = body["task_id"]
    assert queued_id != first_id
    assert body["status"] == "waiting_human"
    assert body["queued"] is True             # 响应如实说明是排队
    assert len(store.list_review_tasks("PRJ-1")) == 2

    desktops: list[FakeDesktop] = []
    registry = app.state.vps_report_registry

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=registry, task_id=queued_id)
        desktops.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=workflow,
        cache=cache,
        gp_packer_client=FakeGpPacker(),
        callback_base_url=CALLBACK,
        report_secret=SECRET,
        registry=registry,
        desktop_factory=factory,
    )

    # 前一条还在跑：排队的那条不会被领取。
    assert await worker.run_once() is False
    assert workflow.list_steps(queued_id) == []

    # 前一条跑完（停在人工上传）→ 排队的那条被自动领取并推进。
    workflow.transition_task(first_id, "waiting_human", "someone")
    assert await worker.run_once() is True
    steps = {s.step_key: s for s in workflow.list_steps(queued_id)}
    assert steps["verify_sha256"].status == "succeeded"
    assert workflow.get_task(queued_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_first_task_is_not_marked_queued(tmp_path):
    app, store, cache = _app(tmp_path)
    http = TestClient(app, headers={"X-Review-API-Key": "correct-token"})

    created = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})

    assert created.status_code == 201
    assert created.json()["queued"] is False


@pytest.mark.asyncio
async def test_finished_task_does_not_block_a_new_one(tmp_path):
    """跑过一次（停在人工上传 / 失败）之后，同一个项目还能再建任务并被自动领取。"""
    app, store, cache = _app(tmp_path)
    http = TestClient(app, headers={"X-Review-API-Key": "correct-token"})
    workflow = app.state.review_workflow

    first = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    first_id = first.json()["task_id"]
    workflow.plan_steps(first_id, ["resolve_inputs", "upload_to_play_console"], "worker")
    # 模拟上一次已经跑完：停在 waiting_human 等人工上传（带步骤）。
    workflow.transition_task(first_id, "running", "worker")
    workflow.transition_task(first_id, "waiting_human", "worker")

    second = http.post("/api/review/tasks", data={"project_id": "PRJ-1", "source": "web"})
    assert second.status_code == 201
    second_id = second.json()["task_id"]
    assert second_id != first_id

    desktops: list[FakeDesktop] = []
    registry = app.state.vps_report_registry

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=registry, task_id=second_id)
        desktops.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=workflow,
        cache=cache,
        gp_packer_client=FakeGpPacker(),
        callback_base_url=CALLBACK,
        report_secret=SECRET,
        registry=registry,
        desktop_factory=factory,
    )

    assert await worker.run_once() is True
    steps = {s.step_key: s for s in workflow.list_steps(second_id)}
    assert steps["verify_sha256"].status == "succeeded"
    assert workflow.get_task(second_id).status == "waiting_human"
