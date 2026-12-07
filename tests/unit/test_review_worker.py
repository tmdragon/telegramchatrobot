"""提审自动化 worker 的单测：领取规则、步骤回写、canary 自检、校验失败。

远程桌面用假实现——真跑需要一台 VPS 和 Playwright，不适合进单测。
"""
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.models.project import Field, Project, SheetView
from src.review.remote_desktop import RemoteDesktopError
from src.review.vps_report import KIND_CANARY, KIND_REPORT, ReportRegistry
from src.review.worker import ReviewWorker, STEP_KEYS
from src.store.db import Store
from src.web.cache import ProjectCache
from src.web.review_workflow import ReviewWorkflow

VPS_CELL = (
    "https://host.invalid/i/remote/35?type=share&key=SECRETKEY&ipAddress=1.2.3.4\n"
    "访问密码：SECRETPW 企业名称：ACME 服务器名称：srv 链接有效期至：2099-01-01 00:00:00"
)
SECRET = "s" * 32
CALLBACK = "https://example.test"
LINK = {
    "url": "https://packer.invalid/u/PRJ-1/aab?sig=SIGNATURE",
    "filename": "PRJ-1-release(7).aab",
    "size": 63690932,
    "sha256": "CB6345ADCD752597654F626E07BFB60EF0C14EBAD43C6E31EA95B9ECA980C351",
}
GOOD_SHA = LINK["sha256"]

_TOKEN_RE = re.compile(r"X-Vps-Report-Token: ([^']+)'")


def _project(value: str = VPS_CELL) -> Project:
    return Project(
        project_id="PRJ-1",
        project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(
                name="VPS虚拟机信息", value=value, column_index=2, row_index=2,
                recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


class FakeGpPacker:
    def __init__(self, link: dict):
        self.link = link
        self.calls = []

    async def get_public_link(self, project_id, type_="aab"):
        self.calls.append((project_id, type_))
        return self.link


class FakeDesktop:
    """按命令里的令牌把回执投递回 registry，模拟 VPS 上的 curl。"""

    def __init__(self, share_url, password, *, registry, task_id,
                 canary_misses=0, report_payload=None, report_misses=0,
                 console_ready=True, navy_ratio=0.14):
        self.share_url = share_url
        self.password = password
        self._registry = registry
        self._task_id = task_id
        self._canary_misses = canary_misses
        self._report_misses = report_misses
        self._report_payload = report_payload
        self._console_ready = console_ready
        self._navy_ratio = navy_ratio
        self.opened = False
        self.console_ready_called = 0
        self.commands: list[str] = []
        self.keys: list[str] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def open(self):
        self.opened = True

    async def ensure_console(self):
        """模拟按深蓝像素找控制台并拿焦点。"""
        self.console_ready_called += 1
        if not self._console_ready:
            raise RemoteDesktopError("PowerShell 控制台没起来")
        return SimpleNamespace(navy_ratio=self._navy_ratio, rect=(0, 0, 1600, 1024),
                               console_point=(100, 100))

    async def type_command(self, text, delay=120):
        # 真实实现里字符只有在控制台有焦点时才会被接走。
        if self.console_ready_called == 0:
            raise AssertionError("type_command 之前必须先 ensure_console()")
        self.commands.append(text)

    async def press(self, key):
        self.keys.append(key)
        if key != "Enter" or not self.commands:
            return
        command = self.commands[-1]
        if "/vps-canary/" in command:
            if self._canary_misses > 0:
                self._canary_misses -= 1
                return
            self._registry.deliver(self._task_id, KIND_CANARY, {"ok": True})
        elif "/vps-report/" in command:
            if self._report_misses > 0:
                self._report_misses -= 1
                return
            payload = self._report_payload
            if payload is None:
                payload = {"size": LINK["size"], "sha256": GOOD_SHA}
            self._registry.deliver(self._task_id, KIND_REPORT, payload)


@pytest.fixture
def env(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    workflow = ReviewWorkflow(store, cache)
    registry = ReportRegistry()
    return store, cache, workflow, registry


def _worker(env, *, desktop_kwargs=None, link=None, secret=SECRET, callback=CALLBACK):
    store, cache, workflow, registry = env
    created: list[FakeDesktop] = []

    def factory(share_url, password):
        desktop = FakeDesktop(
            share_url, password, registry=registry, task_id=_worker.task_id,
            **(desktop_kwargs or {}),
        )
        created.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=workflow,
        cache=cache,
        gp_packer_client=FakeGpPacker(link if link is not None else LINK),
        callback_base_url=callback,
        report_secret=secret,
        registry=registry,
        desktop_factory=factory,
    )
    worker._created = created
    return worker


def _steps(workflow, task_id):
    return {step.step_key: step for step in workflow.list_steps(task_id)}


# ---------- 领取规则 ----------


@pytest.mark.asyncio
async def test_run_once_ignores_tasks_that_already_have_steps(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    workflow.plan_steps(task.task_id, ["resolve_inputs"], "someone")
    worker = _worker(env)
    _worker.task_id = task.task_id

    assert await worker.run_once() is False
    assert workflow.list_steps(task.task_id)[0].step_key == "resolve_inputs"


@pytest.mark.asyncio
async def test_duplicate_tasks_for_same_project_run_once(env):
    """重复点「创建任务」留下的重复任务，不能把同一台 VPS 跑好几遍。"""
    store, cache, workflow, registry = env
    first = workflow.start_task("PRJ-1", "web")
    second = workflow.start_task("PRJ-1", "web")
    worker = _worker(env)
    _worker.task_id = first.task_id

    assert await worker.run_once() is True
    # 第一个任务开过工了，第二个不该再被领取。
    assert await worker.run_once() is False
    assert workflow.list_steps(second.task_id) == []


@pytest.mark.asyncio
async def test_run_once_returns_false_when_nothing_to_do(env):
    worker = _worker(env)
    _worker.task_id = "none"
    assert await worker.run_once() is False


# ---------- 正常路径 ----------


@pytest.mark.asyncio
async def test_happy_path_downloads_verifies_and_waits_for_human(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True

    steps = _steps(workflow, task.task_id)
    assert [steps[key].status for key in STEP_KEYS[:4]] == ["succeeded"] * 4
    # 上传保持人工：挂成 blocked_human，任务回 waiting_human。
    assert steps["upload_to_play_console"].status == "blocked_human"
    assert steps["submit_for_review"].status == "pending"
    assert workflow.get_task(task.task_id).status == "waiting_human"

    desktop = worker._created[0]
    assert desktop.opened is True
    assert desktop.share_url.startswith("https://host.invalid/")
    assert desktop.password == "SECRETPW"
    # 下载命令里带的是权威链接，回调地址指向我们自己的后台。
    report_command = desktop.commands[-1]
    assert LINK["url"] in report_command
    assert f"{CALLBACK}/api/review/vps-report/{task.task_id}" in report_command


@pytest.mark.asyncio
async def test_canary_miss_triggers_ime_toggle_then_succeeds(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"canary_misses": 1})
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    desktop = worker._created[0]
    # 第一次 canary 没回来 → 按了一次 Ctrl+Space → 第二次通了。
    assert desktop.keys.count("Control+Space") == 1
    assert workflow.get_task(task.task_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_console_is_opened_and_focused_before_typing(env):
    """敲命令前必须先把 PowerShell 控制台弄出来并拿到焦点。

    回归测试：2026-12-08 线上首次实跑时 worker 从不调用 ensure_console()，
    字符没有接收方，canary 回执永远不来，任务卡在 download_aab_on_vps 落 failed。
    """
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    desktop = worker._created[0]
    # FakeDesktop.type_command 在 ensure_console 没被调用过时会直接断言失败。
    assert desktop.console_ready_called >= 1
    # 清残留用 Esc 而不是先回车：先回车会把上一轮的半行**执行掉**。
    assert desktop.keys.index("Escape") < desktop.keys.index("Enter")


@pytest.mark.asyncio
async def test_console_not_available_fails_download_step(env):
    """控制台开不起来 → 下载那步失败，不要把错报成 canary 超时。"""
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"console_ready": False})
    _worker.task_id = task.task_id
    monkey = pytest.MonkeyPatch()
    monkey.setattr("src.review.worker.CANARY_TIMEOUT", 0.05)
    try:
        await worker.run_once()
    finally:
        monkey.undo()

    steps = _steps(workflow, task.task_id)
    assert steps["download_aab_on_vps"].status == "failed"
    error = steps["download_aab_on_vps"].error or ""
    assert "控制台" in error
    assert workflow.get_task(task.task_id).status == "failed"


@pytest.mark.asyncio
async def test_canary_never_arriving_fails_the_task(env, monkeypatch):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"canary_misses": 99})
    _worker.task_id = task.task_id
    # 真跑要等 3×25 秒；单测里把等待压到几十毫秒。
    monkeypatch.setattr("src.review.worker.CANARY_TIMEOUT", 0.05)

    assert await worker.run_once() is True
    steps = _steps(workflow, task.task_id)
    assert steps["download_aab_on_vps"].status == "failed"
    assert workflow.get_task(task.task_id).status == "failed"
    # 错误信息里不能有凭据。
    error = workflow.get_task(task.task_id).error or ""
    assert "SECRETKEY" not in error and "SECRETPW" not in error


# ---------- 校验失败 ----------


@pytest.mark.asyncio
async def test_sha256_mismatch_fails_verify_step(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={
        "report_payload": {"size": LINK["size"], "sha256": "0" * 64},
    })
    _worker.task_id = task.task_id

    await worker.run_once()
    steps = _steps(workflow, task.task_id)
    assert steps["download_aab_on_vps"].status == "succeeded"
    assert steps["verify_sha256"].status == "failed"
    assert workflow.get_task(task.task_id).status == "failed"


@pytest.mark.asyncio
async def test_size_mismatch_fails_verify_step(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={
        "report_payload": {"size": LINK["size"] + 1, "sha256": GOOD_SHA},
    })
    _worker.task_id = task.task_id

    await worker.run_once()
    assert _steps(workflow, task.task_id)["verify_sha256"].status == "failed"


@pytest.mark.asyncio
async def test_vps_reported_download_error_fails_download_step(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={
        "report_payload": {"error": "download_failed"},
    })
    _worker.task_id = task.task_id

    await worker.run_once()
    assert _steps(workflow, task.task_id)["download_aab_on_vps"].status == "failed"


@pytest.mark.asyncio
async def test_report_timeout_fails_download_step(env, monkeypatch):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"report_misses": 1})
    _worker.task_id = task.task_id
    monkeypatch.setattr("src.review.worker.REPORT_TIMEOUT", 0.05)

    await worker.run_once()
    assert _steps(workflow, task.task_id)["download_aab_on_vps"].status == "failed"


# ---------- 前置条件 ----------


@pytest.mark.asyncio
async def test_missing_report_secret_fails_before_touching_vps(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, secret="")
    _worker.task_id = task.task_id

    await worker.run_once()
    # 前置条件不满足：远程桌面根本没打开，resolve_inputs 直接失败。
    assert worker._created == []
    assert _steps(workflow, task.task_id)["resolve_inputs"].status == "failed"
    assert workflow.get_task(task.task_id).status == "failed"


@pytest.mark.asyncio
async def test_missing_callback_base_url_fails_before_touching_vps(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, callback="")
    _worker.task_id = task.task_id

    await worker.run_once()
    assert worker._created == []
    assert _steps(workflow, task.task_id)["resolve_inputs"].status == "failed"


@pytest.mark.asyncio
async def test_project_without_vps_fails_resolve_inputs(env):
    store, cache, workflow, registry = env
    task = workflow.start_task("PRJ-1", "web")
    # 任务建好之后表里的 vps_info 被清空了。
    cache.replace([_project(value="")])
    worker = _worker(env)
    _worker.task_id = task.task_id

    await worker.run_once()
    steps = _steps(workflow, task.task_id)
    assert steps["resolve_inputs"].status == "failed"
    assert workflow.get_task(task.task_id).status == "failed"
