"""提审自动化 worker 的单测：领取规则、步骤回写、canary 自检、校验失败、构建分支。

远程桌面用假实现——真跑需要一台 VPS 和 Playwright，不适合进单测。
gp-packer 也用假实现：**不许真发构建请求**。
"""
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from src.gp_packer_errors import GpPackerConflict, GpPackerNotFound, GpPackerRateLimited
from src.models.project import Field, Project, SheetView
from src.review.build import BuildCoordinator
from src.review.build_callback import record_build_result
from src.review.remote_desktop import RemoteDesktopError
from src.review.vps_report import KIND_CANARY, KIND_IME_CHECK, KIND_IME_REMOVE, KIND_REPORT, ReportRegistry
from src.review.worker import ReviewWorker, STEP_KEYS
from src.store.db import Store
from src.store.review_build import ReviewBuildStore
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
    """有链接就返回；``missing=True`` 模拟「该 appid 没有 AAB 构建」（404）。"""

    def __init__(self, link: dict, *, missing: bool = False):
        self.link = link
        self.missing = missing
        self.calls = []

    async def get_public_link(self, project_id, type_="aab"):
        self.calls.append((project_id, type_))
        if self.missing:
            raise GpPackerNotFound("appid has no aab build", status=404)
        return self.link


class StubBuildPacker(FakeGpPacker):
    """构建链路的假 gp-packer：记录发起次数，按脚本返回构建状态。

    真实语义：构建成功之前 public-link 是 404（没有 AAB），所以
    :meth:`get_public_link` 在 ``_built`` 为假时抛 404。
    """

    def __init__(self, link: dict, *, build_id: int = 12, version_code: int = 7,
                 statuses=None, conflict: bool = False, rate_limited_once: bool = False,
                 listed=None, built: bool = False):
        super().__init__(link, missing=True)
        self.build_id = build_id
        self.version_code = version_code
        # 每次 get_build 依次返回的状态；用完就停在最后一个。
        self.statuses = list(statuses or ["queued"])
        self.conflict = conflict
        self.rate_limited_once = rate_limited_once
        self.listed = listed
        self._built = built
        self.create_calls: list[dict] = []
        self.get_build_calls: list[int] = []
        self.link_calls = 0

    def mark_built(self) -> None:
        """模拟「产物已经登记」，之后 public-link 才有东西可给。"""
        self._built = True

    async def create_build(self, appid, *, build_type="aab", callback_url=None):
        self.create_calls.append(
            {"appid": appid, "build_type": build_type, "callback_url": callback_url}
        )
        if self.conflict:
            raise GpPackerConflict("build already running", status=409)
        return {
            "id": self.build_id,
            "appid": appid,
            "status": "queued",
            "build_type": build_type.upper(),
            "version_code": self.version_code,
            "created_at": "2026-12-08T09:41:02",
        }

    async def get_build(self, build_id, *, tail=0):
        self.get_build_calls.append(build_id)
        if self.rate_limited_once:
            self.rate_limited_once = False
            raise GpPackerRateLimited("rate limit exceeded", status=429)
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        payload = {
            "id": build_id,
            "appid": "PRJ-1",
            "build_type": "AAB",
            "status": status,
            "version_code": self.version_code,
        }
        if status == "succeeded":
            self._built = True
            payload["artifacts"] = [{"filename": self.link["filename"], "size": self.link["size"]}]
            payload["error"] = None
        elif status in ("failed", "canceled"):
            payload["artifacts"] = []
            payload["error"] = "gradle 编译失败"
        return payload

    async def list_builds(self):
        return self.listed or []

    async def get_public_link(self, project_id, type_="aab"):
        self.link_calls += 1
        if not self._built:
            raise GpPackerNotFound("appid has no aab build", status=404)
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
        if "/vps-ime-check/" in command:
            # 默认这台机器没有中文输入法：前置检查只读，什么都不改。
            self._registry.deliver(self._task_id, KIND_IME_CHECK, {"langs": "en-US"})
        elif "/vps-ime-remove/" in command:
            self._registry.deliver(self._task_id, KIND_IME_REMOVE,
                                   {"langs": "en-US", "removed": "1"})
        elif "/vps-canary/" in command:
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
    build_store = ReviewBuildStore(tmp_path / "review.db")
    build_store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    workflow = ReviewWorkflow(store, cache)
    registry = ReportRegistry()
    return store, cache, workflow, registry, build_store


def _worker(env, *, desktop_kwargs=None, link=None, secret=SECRET, callback=CALLBACK,
            packer=None, with_builds=False, on_start_review=None):
    store, cache, workflow, registry, build_store = env
    created: list[FakeDesktop] = []

    def factory(share_url, password):
        desktop = FakeDesktop(
            share_url, password, registry=registry, task_id=_worker.task_id,
            **(desktop_kwargs or {}),
        )
        created.append(desktop)
        return desktop

    gp = packer if packer is not None else FakeGpPacker(link if link is not None else LINK)
    builds = (
        BuildCoordinator(store=build_store, gp_packer=gp, callback_base_url=callback)
        if with_builds
        else None
    )
    worker = ReviewWorker(
        workflow=workflow,
        cache=cache,
        gp_packer_client=gp,
        callback_base_url=callback,
        report_secret=secret,
        registry=registry,
        builds=builds,
        desktop_factory=factory,
        on_start_review=on_start_review,
    )
    worker._created = created
    worker._packer = gp
    return worker


def _steps(workflow, task_id):
    return {step.step_key: step for step in workflow.list_steps(task_id)}


# ---------- 领取规则 ----------


@pytest.mark.asyncio
async def test_run_once_ignores_tasks_that_already_have_steps(env):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    workflow.plan_steps(task.task_id, ["resolve_inputs"], "someone")
    worker = _worker(env)
    _worker.task_id = task.task_id

    assert await worker.run_once() is False
    assert workflow.list_steps(task.task_id)[0].step_key == "resolve_inputs"


@pytest.mark.asyncio
async def test_duplicate_creation_reuses_the_queued_task(env):
    """重复点「创建任务」不会堆任务：同项目已有排队任务时直接复用。"""
    store, cache, workflow, registry, build_store = env
    first = workflow.start_task("PRJ-1", "web")
    second = workflow.start_task("PRJ-1", "web")

    assert second.task_id == first.task_id
    assert len(store.list_review_tasks("PRJ-1")) == 1


@pytest.mark.asyncio
async def test_task_created_while_one_is_in_flight_gets_queued(env):
    """同项目有任务在跑时不再 409：新任务排队，等前一条结束由 worker 领取。"""
    store, cache, workflow, registry, build_store = env
    first = workflow.start_task("PRJ-1", "web")
    workflow.plan_steps(first.task_id, ["resolve_inputs"], "worker")
    workflow.transition_task(first.task_id, "running", "worker")

    queued = workflow.start_task("PRJ-1", "web")
    assert queued.task_id != first.task_id
    assert queued.status == "waiting_human"
    assert store.list_review_steps(queued.task_id) == []
    assert workflow.has_in_flight_task("PRJ-1", exclude_task_id=queued.task_id) is True

    worker = _worker(env)
    _worker.task_id = queued.task_id
    # 前一条还在跑：排队中的这条不会被领取。
    assert await worker.run_once() is False

    # 前一条跑完（停在人工上传）→ 排队的那条被自动领取并推进。
    workflow.transition_task(first.task_id, "waiting_human", "worker")
    assert await worker.run_once() is True
    assert _steps(workflow, queued.task_id)["verify_sha256"].status == "succeeded"
    assert workflow.get_task(queued.task_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_finished_or_failed_task_does_not_block_a_new_one(env):
    """跑过一次（停在人工上传 / failed）之后，同项目还能再建任务并被自动领取。"""
    store, cache, workflow, registry, build_store = env
    old = workflow.start_task("PRJ-1", "web")
    workflow.plan_steps(old.task_id, ["resolve_inputs"], "worker")
    workflow.transition_task(old.task_id, "running", "worker")
    workflow.transition_task(old.task_id, "failed", "worker", error="boom")

    fresh = workflow.start_task("PRJ-1", "web")
    assert fresh.task_id != old.task_id

    worker = _worker(env)
    _worker.task_id = fresh.task_id
    assert await worker.run_once() is True
    assert _steps(workflow, fresh.task_id)["verify_sha256"].status == "succeeded"


@pytest.mark.asyncio
async def test_run_once_returns_false_when_nothing_to_do(env):
    worker = _worker(env)
    _worker.task_id = "none"
    assert await worker.run_once() is False


# ---------- 正常路径 ----------


@pytest.mark.asyncio
async def test_happy_path_downloads_verifies_and_waits_for_human(env):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True

    steps = _steps(workflow, task.task_id)
    # 有链接就不需要构建：build_aab 直接 skipped，其余自动步骤 succeeded。
    assert steps["resolve_inputs"].status == "succeeded"
    assert steps["build_aab"].status == "skipped"
    for key in ("open_remote_desktop", "download_aab_on_vps", "verify_sha256"):
        assert steps[key].status == "succeeded"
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
    store, cache, workflow, registry, build_store = env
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
    store, cache, workflow, registry, build_store = env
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
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"console_ready": False})
    _worker.task_id = task.task_id
    monkey = pytest.MonkeyPatch()
    monkey.setattr("src.review.vps_ops.CANARY_TIMEOUT", 0.05)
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
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"canary_misses": 99})
    _worker.task_id = task.task_id
    # 真跑要等 3×25 秒；单测里把等待压到几十毫秒。
    monkeypatch.setattr("src.review.vps_ops.CANARY_TIMEOUT", 0.05)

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
    store, cache, workflow, registry, build_store = env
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
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={
        "report_payload": {"size": LINK["size"] + 1, "sha256": GOOD_SHA},
    })
    _worker.task_id = task.task_id

    await worker.run_once()
    assert _steps(workflow, task.task_id)["verify_sha256"].status == "failed"


@pytest.mark.asyncio
async def test_vps_reported_download_error_fails_download_step(env):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={
        "report_payload": {"error": "download_failed"},
    })
    _worker.task_id = task.task_id

    await worker.run_once()
    assert _steps(workflow, task.task_id)["download_aab_on_vps"].status == "failed"


@pytest.mark.asyncio
async def test_report_timeout_fails_download_step(env, monkeypatch):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, desktop_kwargs={"report_misses": 1})
    _worker.task_id = task.task_id
    monkeypatch.setattr("src.review.vps_ops.REPORT_TIMEOUT", 0.05)

    await worker.run_once()
    assert _steps(workflow, task.task_id)["download_aab_on_vps"].status == "failed"


# ---------- 前置条件 ----------


@pytest.mark.asyncio
async def test_missing_report_secret_fails_before_touching_vps(env):
    store, cache, workflow, registry, build_store = env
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
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker = _worker(env, callback="")
    _worker.task_id = task.task_id

    await worker.run_once()
    assert worker._created == []
    assert _steps(workflow, task.task_id)["resolve_inputs"].status == "failed"


@pytest.mark.asyncio
async def test_project_without_vps_fails_resolve_inputs(env):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    # 任务建好之后表里的 vps_info 被清空了。
    cache.replace([_project(value="")])
    worker = _worker(env)
    _worker.task_id = task.task_id

    await worker.run_once()
    steps = _steps(workflow, task.task_id)
    assert steps["resolve_inputs"].status == "failed"
    assert workflow.get_task(task.task_id).status == "failed"


# ---------- 构建分支：拿不到 AAB 链接 ----------


def _build_worker(env, **packer_kwargs):
    packer = StubBuildPacker(LINK, **packer_kwargs)
    worker = _worker(env, packer=packer, with_builds=True)
    return worker, packer


@pytest.mark.asyncio
async def test_missing_link_starts_build_once_and_parks_task(env):
    """404（没有 AAB）→ 发起一次构建，任务挂到 awaiting_build，不开远程桌面。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["queued"])
    _worker.task_id = task.task_id

    assert await worker.run_once() is True

    assert len(packer.create_calls) == 1
    call = packer.create_calls[0]
    assert call["appid"] == "PRJ-1"
    assert call["build_type"] == "aab"
    assert call["callback_url"].startswith(
        f"{CALLBACK}/api/review/build-callback/{task.task_id}?token="
    )
    steps = _steps(workflow, task.task_id)
    assert steps["build_aab"].status == "awaiting_build"
    assert workflow.get_task(task.task_id).status == "awaiting_build"
    # 还在等构建：VPS 没被唤醒。
    assert worker._created == []

    # 再扫一轮：构建还没终态 → 不重复发起，也不领别的任务。
    assert await worker.run_once() is False
    assert len(packer.create_calls) == 1


@pytest.mark.asyncio
async def test_polling_fallback_converges_and_fills_artifact_back(env):
    """对方回调投递失败 → 轮询兜底收敛 → 取链接 → 续跑下载校验。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["queued", "running", "succeeded"])
    _worker.task_id = task.task_id

    assert await worker.run_once() is True          # 发起 + 挂起
    assert await worker.run_once() is False         # queued，还没终态
    assert await worker.run_once() is False         # running，还没终态
    assert workflow.get_task(task.task_id).status == "awaiting_build"
    assert await worker.run_once() is True          # succeeded → 续跑

    assert len(packer.create_calls) == 1
    assert packer.get_build_calls == [12, 12, 12]
    # 取到权威链接并填回任务：sha256 与 version_code。
    # link_calls=2：第一次是 resolve_inputs 的探测（404），第二次是构建成功后的正式取链接。
    assert packer.link_calls == 2
    stored = workflow.get_task(task.task_id)
    assert stored.artifact_sha256 == LINK["sha256"]
    assert stored.version_code == 7
    assert stored.status == "waiting_human"

    steps = _steps(workflow, task.task_id)
    assert steps["build_aab"].status == "succeeded"
    for key in ("open_remote_desktop", "download_aab_on_vps", "verify_sha256"):
        assert steps[key].status == "succeeded"
    assert steps["upload_to_play_console"].status == "blocked_human"
    # 下载命令用的是刚取到的权威链接。
    assert LINK["url"] in worker._created[0].commands[-1]


@pytest.mark.asyncio
async def test_failed_build_fails_step_without_retry(env):
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["failed"])
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    assert await worker.run_once() is True

    steps = _steps(workflow, task.task_id)
    assert steps["build_aab"].status == "failed"
    assert "gradle" in (steps["build_aab"].error or "")
    assert workflow.get_task(task.task_id).status == "failed"
    # 失败不自动重试：再扫几轮都不会再发起构建，也不会去碰 VPS。
    for _ in range(3):
        assert await worker.run_once() is False
    assert len(packer.create_calls) == 1
    assert worker._created == []


@pytest.mark.asyncio
async def test_conflict_adopts_running_build_instead_of_re_enqueue(env):
    """409：同 appid 已有构建在跑 → 领养它，不重复发起。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(
        env,
        conflict=True,
        listed=[{"id": 99, "appid": "PRJ-1", "status": "running", "version_code": 8}],
        statuses=["succeeded"],
    )
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    assert len(packer.create_calls) == 1          # 只试了一次，没有重发
    row = build_store.get(task.task_id)
    assert row.build_id == 99
    assert row.adopted is True
    assert workflow.get_task(task.task_id).status == "awaiting_build"

    assert await worker.run_once() is True        # 轮询领养的那条构建 → 续跑
    assert packer.get_build_calls == [99]
    assert len(packer.create_calls) == 1
    assert workflow.get_task(task.task_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_rate_limited_poll_keeps_task_waiting(env):
    """429 只退避/下轮再试，不能把任务判失败。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["succeeded"], rate_limited_once=True)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True        # 发起 + 挂起
    assert await worker.run_once() is False       # 轮询被限流 → 继续等
    assert workflow.get_task(task.task_id).status == "awaiting_build"
    assert _steps(workflow, task.task_id)["build_aab"].status == "awaiting_build"

    assert await worker.run_once() is True        # 下一轮轮询成功 → 续跑
    assert workflow.get_task(task.task_id).status == "waiting_human"
    assert len(packer.create_calls) == 1


@pytest.mark.asyncio
async def test_callback_result_resumes_without_polling(env):
    """回调已经把结果落库 → 下一轮直接续跑，不再打构建查询接口。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["queued"])
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    assert len(packer.create_calls) == 1
    # 回调已经把结果落库 → 产物也算登记好了。
    packer.mark_built()
    recorded = record_build_result(
        build_store,
        task.task_id,
        {
            "id": 12,
            "appid": "PRJ-1",
            "build_type": "AAB",
            "status": "succeeded",
            "version_code": 7,
            "error": None,
            "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}],
        },
    )
    assert recorded is not None

    assert await worker.run_once() is True
    assert packer.get_build_calls == []          # 没有轮询
    assert workflow.get_task(task.task_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_build_row_is_recovered_after_worker_crash(env):
    """发起后进程崩了（任务还停在 running）→ 下一轮照样被捡回来，不会卡死。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    worker, packer = _build_worker(env, statuses=["succeeded"])
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    # 模拟崩溃：任务状态没来得及挂起。
    workflow.transition_task(task.task_id, "running", "someone")
    assert build_store.get(task.task_id).consumed is False

    assert await worker.run_once() is True
    assert len(packer.create_calls) == 1
    assert workflow.get_task(task.task_id).status == "waiting_human"


# ---------- 开始提审 → 状态写回 ----------


@pytest.mark.asyncio
async def test_claiming_task_marks_review_started_once(env):
    """领取任务 = 开始提审 → 触发一次状态写回（写「复审中」由 main.py 接线）。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")
    marked: list[str] = []

    async def on_start(project_id):
        marked.append(project_id)

    worker = _worker(env, on_start_review=on_start)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    assert marked == ["PRJ-1"]

    # 任务已经开过工：再扫不会再触发（也不会被重复领取）。
    assert await worker.run_once() is False
    assert marked == ["PRJ-1"]


@pytest.mark.asyncio
async def test_status_write_failure_does_not_fail_the_task(env):
    """状态写回失败只记日志，不能把提审任务带崩。"""
    store, cache, workflow, registry, build_store = env
    task = workflow.start_task("PRJ-1", "web")

    async def boom(project_id):
        raise RuntimeError("gspread quota exceeded")

    worker = _worker(env, on_start_review=boom)
    _worker.task_id = task.task_id

    assert await worker.run_once() is True
    steps = _steps(workflow, task.task_id)
    assert steps["verify_sha256"].status == "succeeded"
    assert workflow.get_task(task.task_id).status == "waiting_human"


@pytest.mark.asyncio
async def test_status_write_is_not_triggered_when_nothing_to_pick(env):
    store, cache, workflow, registry, build_store = env
    marked: list[str] = []

    async def on_start(project_id):
        marked.append(project_id)

    worker = _worker(env, on_start_review=on_start)
    _worker.task_id = "none"

    assert await worker.run_once() is False
    assert marked == []
