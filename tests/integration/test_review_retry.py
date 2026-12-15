"""失败任务「从失败步骤重试」：接口 + worker 续跑 + 页面入口。

全部用 stub：不连真实 VPS、不发消息、不碰真实表格。
"""
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from src.gp_packer_errors import GpPackerAuthError, GpPackerNotFound
from src.models.project import Field, Project, SheetView
from src.review.build import BuildCoordinator
from src.review.vps_report import KIND_CANARY, KIND_IME_CHECK, KIND_IME_REMOVE, KIND_REPORT, ReportRegistry
from src.review.worker import ReviewWorker
from src.store.db import Store
from src.store.review_build import ReviewBuildStore
from src.store.review_retry import ReviewRetryStore
from src.web.app import create_app
from src.web.cache import ProjectCache
from src.web.review_workflow import ReviewWorkflow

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
            spreadsheet_id="ss1", sheet_name="项目主表",
            fields=[Field(name="VPS虚拟机信息", value=VPS_CELL, column_index=2, row_index=2,
                          recognized_as="vps_info")],
            fetched_at=datetime.now(timezone.utc),
        )],
    )


class StubPacker:
    """可脚本化的假 gp-packer：记录 create_build 次数，可让 public-link 先 404。"""

    def __init__(self, *, link=None, create_error=None):
        self._link = link if link is not None else LINK
        self._create_error = create_error
        self.create_calls: list[dict] = []
        self.link_calls = 0

    async def get_public_link(self, appid, *, type_="aab"):
        self.link_calls += 1
        if isinstance(self._link, Exception):
            raise self._link
        return self._link

    async def create_build(self, appid, *, build_type="aab", callback_url=None):
        self.create_calls.append({"appid": appid, "callback_url": callback_url})
        if self._create_error is not None:
            raise self._create_error
        return {"id": 12 + len(self.create_calls), "appid": appid, "status": "queued",
                "build_type": "AAB", "version_code": 7}

    async def get_build(self, build_id, *, tail=0):
        return {"id": build_id, "appid": "PRJ-1", "status": "succeeded", "version_code": 7,
                "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}]}

    async def list_builds(self):
        return []


class FakeDesktop:
    def __init__(self, share_url, password, *, registry, task_id):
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
    db = tmp_path / "review.db"
    store = Store(db)
    store.init_schema()
    build_store = ReviewBuildStore(db)
    build_store.init_schema()
    retry_store = ReviewRetryStore(db)
    retry_store.init_schema()
    cache = ProjectCache()
    cache.replace([_project()])
    workflow = ReviewWorkflow(store, cache)
    registry = ReportRegistry()
    cfg = MagicMock()
    cfg.review_api_key = "correct-token"
    cfg.review_vps_report_secret = SECRET
    app = create_app(cfg, store, MagicMock(), MagicMock())
    _bind_machine(app)
    app.state.cache = cache
    app.state.review_workflow.cache = cache
    app.state.review_build_store = build_store
    app.state.review_retry_store = retry_store
    return SimpleNamespace(
        app=app, store=store, cache=cache, workflow=workflow, registry=registry,
        build_store=build_store, retry_store=retry_store,
        http=TestClient(app, headers={"X-Review-API-Key": "correct-token"}),
    )


def _worker(env, packer, *, retries=True):
    created: list[FakeDesktop] = []

    def factory(share_url, password):
        desktop = FakeDesktop(share_url, password, registry=env.registry,
                              task_id=_worker.task_id)
        created.append(desktop)
        return desktop

    worker = ReviewWorker(
        workflow=env.workflow,
        cache=env.cache,
        gp_packer_client=packer,
        callback_base_url=CALLBACK,
        report_secret=SECRET,
        registry=env.registry,
        builds=BuildCoordinator(store=env.build_store, gp_packer=packer,
                                callback_base_url=CALLBACK),
        retries=env.retry_store if retries else None,
        desktop_factory=factory,
    )
    worker._created = created
    return worker


def _fail_task_at(env, step_key: str, *, task=None) -> str:
    """建一条任务并把它推到指定步骤失败。"""
    workflow = env.workflow
    task = task or workflow.start_task("PRJ-1", "web")
    workflow.plan_steps(task.task_id, [
        "resolve_inputs", "build_aab", "open_remote_desktop", "download_aab_on_vps",
        "verify_sha256", "upload_to_play_console", "submit_for_review",
    ], "worker")
    steps = {s.step_key: s for s in workflow.list_steps(task.task_id)}

    def drive(key, target):
        step = steps[key]
        if target == "skipped":
            workflow.update_step(step.step_id, "skipped", "worker")
            return
        for status in ("ready", "running", target):
            workflow.update_step(step.step_id, status, "worker")

    for key in ("resolve_inputs", "build_aab", "open_remote_desktop",
                "download_aab_on_vps", "verify_sha256"):
        if key == step_key:
            break
        drive(key, "succeeded")
    for status in ("ready", "running", "failed"):
        workflow.update_step(steps[step_key].step_id, status, "worker",
                             error="boom" if status == "failed" else None)
    workflow.transition_task(task.task_id, "running", "worker")
    workflow.transition_task(task.task_id, "failed", "worker", error="boom")
    return task.task_id


# ---------- 接口 ----------

def test_retry_resets_only_incomplete_steps(env):
    task_id = _fail_task_at(env, "download_aab_on_vps")

    response = env.http.post(f"/api/review/tasks/{task_id}/retry")

    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is True
    assert body["retry_from"] == "download_aab_on_vps"
    steps = {s.step_key: s for s in env.workflow.list_steps(task_id)}
    # 已完成的步骤保持成功，不回退。
    assert steps["resolve_inputs"].status == "succeeded"
    assert steps["open_remote_desktop"].status == "succeeded"
    # 失败那一步被拨回 ready。
    assert steps["download_aab_on_vps"].status == "ready"
    # 任务状态仍是 failed，等 worker 领取。
    assert env.workflow.get_task(task_id).status == "failed"
    assert env.retry_store.get(task_id) is not None


def test_retry_rejects_non_failed_task(env):
    task = env.workflow.start_task("PRJ-1", "web")
    response = env.http.post(f"/api/review/tasks/{task.task_id}/retry")
    assert response.status_code == 409
    assert "failed" in response.json()["detail"]


def test_retry_rejects_unknown_task(env):
    assert env.http.post("/api/review/tasks/no-such-task/retry").status_code == 404


def test_retry_is_not_automatic(env):
    """没人点重试 → worker 不会碰失败任务。"""
    task_id = _fail_task_at(env, "download_aab_on_vps")
    worker = _worker(env, StubPacker())
    _worker.task_id = task_id

    import asyncio

    assert asyncio.run(worker.run_once()) is False
    assert env.retry_store.list_pending() == []


# ---------- worker 续跑 ----------

def test_worker_resumes_from_failed_step_without_rerunning_done_steps(env):
    task_id = _fail_task_at(env, "download_aab_on_vps")
    assert env.http.post(f"/api/review/tasks/{task_id}/retry").status_code == 200

    packer = StubPacker()
    worker = _worker(env, packer)
    _worker.task_id = task_id

    import asyncio

    assert asyncio.run(worker.run_once()) is True

    steps = {s.step_key: s for s in env.workflow.list_steps(task_id)}
    assert steps["download_aab_on_vps"].status == "succeeded"
    assert steps["verify_sha256"].status == "succeeded"
    assert steps["upload_to_play_console"].status == "blocked_human"
    assert env.workflow.get_task(task_id).status == "waiting_human"
    # 重试请求只消费一次。
    assert env.retry_store.get(task_id) is None
    # 已完成步骤的 attempt 没被再跑一遍（下载那步是重试的这一次）。
    assert steps["resolve_inputs"].attempt == 1
    # 下载链接是现取的权威值。
    assert packer.link_calls == 1
    # 远程桌面要重新开会话才能敲命令，但 open_remote_desktop 步骤保持 succeeded。
    assert worker._created and worker._created[0].opened is True
    assert steps["open_remote_desktop"].attempt == 1


def test_retry_of_build_step_re_enqueues_the_build(env):
    """构建那步因为对方 403 失败 → 重试时重新发起构建（旧记录丢掉）。"""
    task_id = _fail_task_at(env, "build_aab")
    # 上一次失败留下了一条构建记录。
    from src.models.review import ReviewBuild

    env.build_store.save(ReviewBuild(
        task_id=task_id, appid="PRJ-1", build_type="aab", build_id=99,
        callback_token_hash="x", status="queued",
    ))
    assert env.http.post(f"/api/review/tasks/{task_id}/retry").status_code == 200

    # 这次授权下来了：public-link 仍然 404 → 走构建。
    packer = StubPacker(link=GpPackerNotFound("no aab", status=404))
    worker = _worker(env, packer)
    _worker.task_id = task_id

    import asyncio

    assert asyncio.run(worker.run_once()) is True
    assert len(packer.create_calls) == 1              # 重新发起了一次
    assert env.build_store.get(task_id).build_id != 99  # 旧记录被替换
    steps = {s.step_key: s for s in env.workflow.list_steps(task_id)}
    assert steps["build_aab"].status == "awaiting_build"
    assert env.workflow.get_task(task_id).status == "awaiting_build"


def test_retry_still_fails_without_builds_grant(env):
    """授权没下来就点重试：还是 403，任务再次落 failed（不会自动反复重试）。"""
    task_id = _fail_task_at(env, "build_aab")
    assert env.http.post(f"/api/review/tasks/{task_id}/retry").status_code == 200

    packer = StubPacker(
        link=GpPackerNotFound("no aab", status=404),
        create_error=GpPackerAuthError("forbidden", status=403),
    )
    worker = _worker(env, packer)
    _worker.task_id = task_id

    import asyncio

    assert asyncio.run(worker.run_once()) is True
    steps = {s.step_key: s for s in env.workflow.list_steps(task_id)}
    assert steps["build_aab"].status == "failed"
    assert env.workflow.get_task(task_id).status == "failed"
    assert env.retry_store.get(task_id) is None     # 请求已消费，不会自己再试
    # 再扫一轮也不会重试（没人再点）。
    assert asyncio.run(worker.run_once()) is False


def test_multiple_failed_tasks_can_each_be_retried(env):
    first = _fail_task_at(env, "download_aab_on_vps")
    second = _fail_task_at(env, "verify_sha256")

    assert env.http.post(f"/api/review/tasks/{first}/retry").status_code == 200
    assert env.http.post(f"/api/review/tasks/{second}/retry").status_code == 200
    assert set(env.retry_store.list_pending()) == {first, second}


# ---------- 页面 ----------

def test_failed_card_shows_retry_button(env):
    task_id = _fail_task_at(env, "download_aab_on_vps")
    text = env.http.get("/review").text
    assert f'data-retry-task="{task_id}"' in text
    assert "从失败步骤重试" in text
    assert "不会重新建任务" in text

    assert env.http.post(f"/api/review/tasks/{task_id}/retry").status_code == 200
    text = env.http.get("/review").text
    assert "已请求重试" in text
    assert f'data-retry-task="{task_id}"' not in text


def test_page_copy_still_has_no_agent_wording(env):
    text = env.http.get("/review").text
    assert "发给 Agent" not in text
    assert "交由人工处理" not in text
