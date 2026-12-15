"""worker 的固定前置编排：自检 → 输入法 →（动过就再自检）→ 才敲业务命令。

2026-12-14 调整顺序的原因：输入法检查是最长、Shift 字符最多的一条命令，放在输入法状态未知的
机器上第一个敲，最容易被吞成语法错误——VPS-008 与 VPS-027 三次尝试服务端 0 次请求，任务直接失败。
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.models.review import ReviewStep
from src.review.vps_report import ReportRegistry
from src.review.worker import ReviewWorker, WorkerError

TASK_ID = "task-1"
LINK = {
    "url": "https://packer.invalid/u/PRJ-1/aab?sig=SIGNATURE",
    "filename": "PRJ-1-release.aab",
    "size": 63690932,
    "sha256": "CB6345ADCD752597654F626E07BFB60EF0C14EBAD43C6E31EA95B9ECA980C351",
}
ACCESS = SimpleNamespace(url="https://share.invalid/x", password="PW")
CLEAN = {"langs": "en-US", "tips": "00000409", "before": "en-US",
         "before_tips": "00000409", "changed": False}
REMOVED = {"langs": "en-US", "tips": "00000409", "before": "zh-Hans-CN",
           "before_tips": "0804:00000409", "changed": True}


class FakeWorkflow:
    def __init__(self, steps):
        self._steps = {step.step_id: step for step in steps}
        self.updates: list[tuple[str, str, str | None]] = []
        self.audits: list = []
        self.store = SimpleNamespace(append_review_audit=self.audits.append)

    def update_step(self, step_id, status, actor, error=None):
        base = self._steps[step_id]
        new = replace(base, status=status, error=error)
        self._steps[step_id] = new
        self.updates.append((base.step_key, status, error))
        return new


class FakeVps:
    def __init__(self, *, ime=None, fail=None):
        self.calls: list[str] = []
        self._ime = ime or CLEAN
        self._fail = fail

    async def ensure_clean_input(self, desktop, task_id):
        self.calls.append("canary")
        if self._fail == "canary":
            raise RuntimeError("输入通道自检失败：服务端 0 次请求")

    async def ensure_english_ime(self, desktop, task_id):
        self.calls.append("ime")
        if self._fail == "ime":
            raise RuntimeError("输入法检查失败：服务端 0 次请求")
        return self._ime

    async def download_and_report(self, desktop, task_id, link):
        self.calls.append("download")
        return {"size": link["size"], "sha256": link["sha256"]}

    def verify(self, payload, link):
        self.calls.append("verify")


class FakeDesktop:
    def __init__(self, open_error=None):
        self._open_error = open_error
        self.opened = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return None

    async def open(self):
        self.opened = True
        if self._open_error is not None:
            raise self._open_error


def _by_key() -> dict[str, ReviewStep]:
    keys = ("open_remote_desktop", "download_aab_on_vps", "verify_sha256")
    return {
        key: ReviewStep(step_id=f"sid-{key}", task_id=TASK_ID, step_key=key,
                        seq=index + 1, status="pending")
        for index, key in enumerate(keys)
    }


def _worker(workflow, vps, desktop) -> ReviewWorker:
    worker = ReviewWorker(
        workflow=workflow,
        cache=SimpleNamespace(get=lambda project_id: None),
        gp_packer_client=None,
        callback_base_url="https://example.test",
        report_secret="s" * 32,
        registry=ReportRegistry(),
        desktop_factory=lambda url, password: desktop,
    )
    worker._vps = vps
    return worker


@pytest.mark.asyncio
async def test_canary_runs_before_the_ime_check():
    workflow = FakeWorkflow(_by_key().values())
    vps = FakeVps()
    worker = _worker(workflow, vps, FakeDesktop())
    await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)
    assert vps.calls == ["canary", "ime", "download", "verify"]


@pytest.mark.asyncio
async def test_input_channel_is_rechecked_after_removing_an_ime():
    """动过语言列表之后，输入法开关状态可能跟着翻——再自检一次才敲业务命令。"""
    workflow = FakeWorkflow(_by_key().values())
    vps = FakeVps(ime=REMOVED)
    worker = _worker(workflow, vps, FakeDesktop())
    await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)
    assert vps.calls == ["canary", "ime", "canary", "download", "verify"]


@pytest.mark.asyncio
async def test_ime_result_is_audited_with_tips():
    workflow = FakeWorkflow(_by_key().values())
    worker = _worker(workflow, FakeVps(ime=REMOVED), FakeDesktop())
    await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)
    entry = next(a for a in workflow.audits if a.action == "ime_removed")
    assert entry.before == "langs=zh-Hans-CN|tips=0804:00000409"
    assert entry.after == "langs=en-US|tips=00000409"


@pytest.mark.asyncio
async def test_preflight_failure_never_types_the_business_command():
    workflow = FakeWorkflow(_by_key().values())
    vps = FakeVps(fail="canary")
    worker = _worker(workflow, vps, FakeDesktop())
    with pytest.raises(WorkerError):
        await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)
    assert "download" not in vps.calls
    entry = next(a for a in workflow.audits if a.action == "preflight_failed")
    assert "0 次请求" in (entry.error or "")


@pytest.mark.asyncio
async def test_ime_failure_never_types_the_business_command():
    workflow = FakeWorkflow(_by_key().values())
    vps = FakeVps(fail="ime")
    worker = _worker(workflow, vps, FakeDesktop())
    with pytest.raises(WorkerError):
        await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)
    assert vps.calls == ["canary", "ime"]
    assert any(a.action == "preflight_failed" for a in workflow.audits)


@pytest.mark.asyncio
async def test_desktop_open_failure_lands_on_the_open_step():
    """打开远程桌面失败必须落在 open_remote_desktop 这一步上。

    2026-12-13 的 MZ-M60010 就是在 ``desktop.open()`` 之后才 ``_begin`` 这一步，
    结果任务 failed 却没有任何步骤带失败原因，页面显示「等待开始 · 已完成 1/7」。
    """
    workflow = FakeWorkflow(_by_key().values())
    vps = FakeVps()
    worker = _worker(workflow, vps, FakeDesktop(open_error=RuntimeError("没等到远程桌面")))
    with pytest.raises(WorkerError):
        await worker._drive_download(TASK_ID, _by_key(), ACCESS, LINK)

    failed = [u for u in workflow.updates if u[1] == "failed"]
    assert len(failed) == 1
    assert failed[0][0] == "open_remote_desktop"
    assert "没等到远程桌面" in (failed[0][2] or "")
    assert vps.calls == []          # 桌面都没开出来，一步命令都不该敲
