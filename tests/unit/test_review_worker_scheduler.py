"""提审 worker 的定时任务注册 + 新增配置项。"""
import pytest

from src.scheduler.jobs import REVIEW_WORKER_INTERVAL_SECONDS, add_review_worker_job


class _FakeWorker:
    def __init__(self):
        self.runs = 0

    async def run_once(self) -> bool:
        self.runs += 1
        return True


def test_returns_none_when_no_worker():
    assert add_review_worker_job(None, None) is None


def test_keeps_existing_scheduler_when_no_worker():
    sentinel = object()
    assert add_review_worker_job(sentinel, None) is sentinel


def test_creates_scheduler_when_absent():
    scheduler = add_review_worker_job(None, _FakeWorker())
    assert scheduler is not None
    jobs = scheduler.get_jobs()
    assert [job.id for job in jobs] == ["review-worker"]


def test_job_is_serial_and_interval_triggered():
    scheduler = add_review_worker_job(None, _FakeWorker())
    job = scheduler.get_jobs()[0]
    # 串行：同一时刻只允许一个实例，否则两台 VPS 会同时被操作。
    assert job.max_instances == 1
    assert job.coalesce is True
    assert job.trigger.interval.total_seconds() == REVIEW_WORKER_INTERVAL_SECONDS


def test_appends_to_existing_scheduler():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler

    existing = AsyncIOScheduler()
    existing.add_job(lambda: None, id="other")
    scheduler = add_review_worker_job(existing, _FakeWorker())
    assert scheduler is existing
    assert {job.id for job in scheduler.get_jobs()} == {"other", "review-worker"}


@pytest.mark.asyncio
async def test_wrapper_swallows_worker_crash():
    """worker 崩了不能冒到 scheduler，否则 job 会被摘掉。"""
    from src.scheduler.jobs import _review_worker_wrapper

    class Boom:
        async def run_once(self):
            raise RuntimeError("boom")

    await _review_worker_wrapper(Boom())  # 不抛就算过


@pytest.mark.asyncio
async def test_wrapper_runs_worker():
    from src.scheduler.jobs import _review_worker_wrapper

    worker = _FakeWorker()
    await _review_worker_wrapper(worker)
    assert worker.runs == 1
