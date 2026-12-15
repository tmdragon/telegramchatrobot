"""端到端：发起构建 → 模拟对方回调 → 取链接 → 任务推进到下载校验并停在人工上传。

全部用本机 stub：**不向 gp.theluckypatti.com 发任何请求**。
真实的部分：FastAPI 路由、SQLite、worker 的状态机与步骤回写、回调令牌校验。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from httpx import ASGITransport, AsyncClient

from src.models.project import Field, Project, SheetView
from src.review.build import BuildCoordinator
from src.review.vps_report import KIND_CANARY, KIND_IME_CHECK, KIND_IME_REMOVE, KIND_REPORT
from src.review.worker import ReviewWorker
from src.store.db import Store
from src.store.review_build import ReviewBuildStore
from src.web.app import create_app
from src.web.cache import ProjectCache

SECRET = "s" * 32
BASE = "https://gplove.me"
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
            fields=[Field(
                name="VPS虚拟机信息", value=VPS_CELL, column_index=2, row_index=2,
                recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


class StubPacker:
    """构建成功之前 public-link 是 404；记录对方收到的 callback_url。"""

    def __init__(self):
        self.create_calls: list[dict] = []
        self.get_build_calls: list[int] = []
        self.link_calls = 0
        self._built = False

    async def create_build(self, appid, *, build_type="aab", callback_url=None):
        self.create_calls.append({"appid": appid, "build_type": build_type,
                                  "callback_url": callback_url})
        return {"id": 12, "appid": appid, "status": "queued", "build_type": "AAB",
                "version_code": 7, "requested_by": "token:gploveme",
                "created_at": "2026-12-08T09:41:02"}

    async def get_build(self, build_id, *, tail=0):
        self.get_build_calls.append(build_id)
        return {"id": build_id, "appid": "PRJ-1", "status": "succeeded", "version_code": 7,
                "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}],
                "error": None}

    async def list_builds(self):
        return []

    async def get_public_link(self, appid, *, type_="aab"):
        self.link_calls += 1
        if not self._built:
            from src.gp_packer_errors import GpPackerNotFound

            raise GpPackerNotFound("appid has no aab build", status=404)
        return LINK


class FakeDesktop:
    """按命令里的回调地址把回执投递回 registry，模拟 VPS 上的 curl。"""

    def __init__(self, share_url, password, *, registry, task_id):
        self.share_url = share_url
        self.password = password
        self._registry = registry
        self._task_id = task_id
        self.commands: list[str] = []
        self.keys: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def open(self):
        return None

    async def ensure_console(self):
        return SimpleNamespace(navy_ratio=0.14, rect=(0, 0, 1600, 1024), console_point=(1, 1))

    async def type_command(self, text, delay=120):
        self.commands.append(text)

    async def press(self, key):
        self.keys.append(key)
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


@pytest.mark.asyncio
async def test_build_callback_then_download_and_verify(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    build_store = ReviewBuildStore(tmp_path / "review.db")
    build_store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = SECRET
    app = create_app(cfg, store, MagicMock(), MagicMock())
    _bind_machine(app)
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.review_build_store = build_store

    workflow = app.state.review_workflow
    registry = app.state.vps_report_registry
    task = workflow.start_task("PRJ-1", "web")

    packer = StubPacker()
    desktops: list[FakeDesktop] = []

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=registry, task_id=task.task_id)
        desktops.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=workflow,
        cache=cache,
        gp_packer_client=packer,
        callback_base_url=BASE,
        report_secret=SECRET,
        registry=registry,
        builds=BuildCoordinator(store=build_store, gp_packer=packer, callback_base_url=BASE),
        desktop_factory=factory,
    )

    # 1) 拿不到 AAB → 发起构建并挂起。
    assert await worker.run_once() is True
    assert len(packer.create_calls) == 1
    callback_url = packer.create_calls[0]["callback_url"]
    parts = urlsplit(callback_url)
    assert parts.scheme == "https"
    assert parts.netloc == "gplove.me"
    assert parts.path == f"/api/review/build-callback/{task.task_id}"
    assert parts.query.startswith("token=")
    assert workflow.get_task(task.task_id).status == "awaiting_build"
    assert desktops == []

    # 2) 模拟对方投递终态回调（对方不转发我们的 Bearer token，只有 URL 里的令牌）。
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as http:
        response = await http.post(
            f"{parts.path}?{parts.query}",
            json={
                "id": 12,
                "appid": "PRJ-1",
                "build_type": "AAB",
                "status": "succeeded",
                "version_code": 7,
                "finished_at": "2026-12-08T09:44:17",
                "error": None,
                "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}],
            },
        )
        assert response.status_code == 200
        assert response.json() == {"ok": True}

        # 重放同一枚令牌 → 401。
        replay = await http.post(f"{parts.path}?{parts.query}", json={"id": 12, "status": "failed"})
        assert replay.status_code == 401

    row = build_store.get(task.task_id)
    assert row.result_received is True
    assert row.status == "succeeded"
    packer._built = True  # 产物已登记，public-link 才有东西

    # 3) 下一轮 worker：不再轮询构建接口，直接取链接、填回任务、续跑下载校验。
    assert await worker.run_once() is True
    assert packer.get_build_calls == []
    assert packer.link_calls == 2  # 第一次 404 探测 + 这一次正式取链接

    stored = workflow.get_task(task.task_id)
    assert stored.artifact_sha256 == LINK["sha256"]
    assert stored.version_code == 7
    assert stored.status == "waiting_human"

    steps = {s.step_key: s for s in workflow.list_steps(task.task_id)}
    assert steps["resolve_inputs"].status == "succeeded"
    assert steps["build_aab"].status == "succeeded"
    assert steps["open_remote_desktop"].status == "succeeded"
    assert steps["download_aab_on_vps"].status == "succeeded"
    assert steps["verify_sha256"].status == "succeeded"
    # 终点仍然是人工上传。
    assert steps["upload_to_play_console"].status == "blocked_human"
    assert steps["submit_for_review"].status == "pending"

    # 下载命令里带的是权威链接，回调地址指向我们自己的后台。
    assert len(desktops) == 1
    report_command = desktops[0].commands[-1]
    assert LINK["url"] in report_command
    assert f"{BASE}/api/review/vps-report/{task.task_id}" in report_command

    # 审计里有回调记录，且不含令牌。
    entries = store.list_review_audit(task.task_id)
    assert any(e.action == "build_result_received" for e in entries)
    dumped = " ".join(f"{e.actor}{e.action}{e.before}{e.after}{e.error}" for e in entries)
    assert parts.query.split("=", 1)[1] not in dumped
