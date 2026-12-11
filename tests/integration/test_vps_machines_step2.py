"""VPS 管理（第 ② 步）：建任务与 worker 改读机器表；表格 VPS 列退化为只读。"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.models.project import Field, Project, SheetView
from src.review.vps_report import KIND_CANARY, KIND_IME_CHECK, KIND_IME_REMOVE, KIND_REPORT, ReportRegistry
from src.review.worker import ReviewWorker
from src.store.db import Store
from src.store.vps_machine import VpsMachineStore
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.review_workflow import ReviewWorkflow

KEY = "correct-token"
SECRET = "s" * 32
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


def _project() -> Project:
    return Project(
        project_id="PRJ-1", project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="项目主表",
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

    async def __aexit__(self, *exc):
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


@pytest.fixture
def env(tmp_path):
    db = tmp_path / "vps2.db"
    store = Store(db)
    store.init_schema()
    machines = VpsMachineStore(db)
    machines.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = KEY
    cfg.review_vps_report_secret = SECRET
    app = create_app(cfg, store, MagicMock(), MagicMock())
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.vps_machine_store = machines
    registry = ReportRegistry()
    return SimpleNamespace(app=app, store=store, cache=cache, machines=machines,
                           registry=registry,
                           http=TestClient(app, headers={"X-Review-API-Key": KEY}))


def _worker(env, task_id):
    created: list[FakeDesktop] = []

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=env.registry, task_id=task_id)
        created.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=env.app.state.review_workflow,
        cache=env.cache,
        gp_packer_client=FakeGpPacker(),
        callback_base_url="https://gplove.me",
        report_secret=SECRET,
        registry=env.registry,
        machines=env.machines,
        desktop_factory=factory,
    )
    worker._created = created
    return worker


# ---------- 建任务读机器表 ----------

def test_start_task_requires_a_bound_machine(env):
    response = env.http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 409
    assert "exactly one VPS machine" in response.json()["detail"]


def test_start_task_uses_machine_id_and_ignores_sheet_cell(env):
    machine = env.machines.create(
        provider="kuniao", share_url="https://machine.invalid/rdp", password="MACHINE-PW",
        external_no="35",
    )
    env.machines.bind(machine["machine_id"], "PRJ-1")

    created = env.http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})

    assert created.status_code == 201
    assert created.json()["vps_id"] == machine["machine_id"]


def test_start_task_rejects_expired_machine_link(env):
    machine = env.machines.create(
        provider="kuniao", share_url="https://machine.invalid/rdp", password="PW",
        expires_at="2000-01-01T00:00:00+00:00",
    )
    env.machines.bind(machine["machine_id"], "PRJ-1")
    response = env.http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 409
    assert "expired" in response.json()["detail"]


def test_deleted_machine_cannot_be_selected(env):
    machine = env.machines.create(provider="kuniao", share_url="https://m.invalid", password="PW")
    env.machines.bind(machine["machine_id"], "PRJ-1")
    env.machines.soft_delete(machine["machine_id"])
    response = env.http.post("/api/review/tasks", json={"project_id": "PRJ-1", "source": "web"})
    assert response.status_code == 409


# ---------- worker 读机器表 ----------

@pytest.mark.asyncio
async def test_worker_uses_machine_credentials_not_sheet(env):
    machine = env.machines.create(
        provider="kuniao", share_url="https://machine.invalid/rdp", password="MACHINE-PW",
    )
    env.machines.bind(machine["machine_id"], "PRJ-1")
    task = env.app.state.review_workflow.start_task("PRJ-1", "web")
    worker = _worker(env, task.task_id)

    assert await worker.run_once() is True

    desktop = worker._created[0]
    # 用的是机器表里的链接与密码，不是表格那一格。
    assert desktop.share_url == "https://machine.invalid/rdp"
    assert desktop.password == "MACHINE-PW"
    steps = {s.step_key: s for s in env.app.state.review_workflow.list_steps(task.task_id)}
    assert steps["verify_sha256"].status == "succeeded"


@pytest.mark.asyncio
async def test_worker_falls_back_to_sheet_for_legacy_task(env):
    """机器表上线前建的任务（vps_id 是表格那格的派生 id）仍能跑。"""
    workflow = ReviewWorkflow(env.store, env.cache)  # 不接机器表 → 走表格分支
    task = workflow.start_task("PRJ-1", "web")
    assert task.vps_id.startswith("vps-")
    worker = _worker(env, task.task_id)

    assert await worker.run_once() is True
    assert worker._created[0].share_url.startswith("https://host.invalid/")


# ---------- 页面 ----------

def test_project_detail_offers_machine_selector(env):
    machine = env.machines.create(
        provider="kuniao", share_url="https://m.invalid", password="PW", external_no="35",
    )
    env.machines.bind(machine["machine_id"], "PRJ-1")
    text = env.http.get("/project/PRJ-1").text
    assert 'id="vps-bind-select"' in text
    assert f'value="{machine["machine_id"]}"' in text
    assert "selected" in text
    assert "去 VPS 管理" in text


def test_sheet_vps_column_is_read_only(env):
    """表格里的 VPS 列退化为只读展示：不能再内联编辑。"""
    project = env.cache.get("PRJ-1")
    field = next(f for s in project.sheets for f in s.fields if f.recognized_as == "vps_info")
    field_id = f"ss1::项目主表::{field.row_index}::{field.column_index}"
    response = env.http.put(f"/api/projects/PRJ-1/fields/{field_id}",
                            json={"new_value": "https://evil.invalid 访问密码：x"})
    assert response.status_code == 400
    assert "locked" in response.json()["detail"]
