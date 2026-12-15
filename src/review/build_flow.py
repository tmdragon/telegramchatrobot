"""等构建结果这一段流程：发起 → 挂起 → 轮询兜底 → 续跑或判失败。

从 :mod:`src.review.worker` 拆出来（worker.py 已经很长），worker 只把
「解析 VPS 信息」「下载校验」「停在人工上传」三个动作注入进来。

关键约束：

- **只发起一次**：构建记录按任务存，:meth:`BuildFlow.start` 已有记录就不再发请求；
  worker 每轮先跑 :meth:`BuildFlow.advance`（处理等结果的任务），再领新任务。
- **不卡死**：构建记录存在但任务状态还没挂起（进程在发起后崩了）也能被 ``advance``
  捡回来——判据是「构建记录还没被处置」，不是任务状态。
- **失败不重试**：构建 failed/canceled、超时、授权被拒都直接落 failed。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from src.models.review import ReviewBuild, ReviewStep, ReviewTask
from src.review.build import (
    MAX_POLLS_PER_RUN,
    BuildCoordinator,
    BuildError,
)
from src.review.steps import BUILD_STEP_KEY, STEP_KEYS

log = logging.getLogger(__name__)

ACTOR = "review-worker"

# 任务已经不需要我们再管的状态：构建记录直接标记已处置。
_DEAD_TASK_STATUSES = frozenset({"cancelled", "completed", "failed"})


class BuildFlow:
    """构建分支的编排。"""

    def __init__(
        self,
        *,
        workflow,
        coordinator: BuildCoordinator,
        resolve_access: Callable[[ReviewTask], Any],
        drive: Callable[..., Any],
        park: Callable[[str, dict[str, ReviewStep]], None],
        scrub: Callable[..., str],
    ) -> None:
        self._workflow = workflow
        self._builds = coordinator
        self._resolve_access = resolve_access
        self._drive = drive
        self._park = park
        self._scrub = scrub

    # ---------- 发起 ----------

    async def start(
        self, task: ReviewTask, by_key: dict[str, ReviewStep], *, retry: bool = False
    ) -> None:
        """发起（或复用）一次构建，把步骤与任务挂到 ``awaiting_build``。

        失败时把构建步骤落 failed 并抛 :class:`BuildError`，由 worker 把任务落 failed。
        ``retry=True`` 表示用户点了「重试」：丢掉上次的构建记录，重新向对方发起。
        """
        step = self._begin(by_key, BUILD_STEP_KEY)
        try:
            row = await self._builds.ensure_build(
                task_id=task.task_id, appid=task.project_id, retry=retry
            )
        except BuildError as exc:
            message = self._scrub(str(exc))
            self._workflow.update_step(step.step_id, "failed", ACTOR, error=message)
            raise BuildError(message) from exc
        self._workflow.update_step(step.step_id, "awaiting_build", ACTOR)
        self._workflow.transition_task(task.task_id, "awaiting_build", ACTOR)
        log.info(
            "review-worker: 任务 %s 已发起 AAB 构建（build_id=%s），等结果",
            task.task_id,
            row.build_id,
        )

    # ---------- 等结果 ----------

    async def advance(self) -> bool:
        """处理还没处置的构建记录。返回这轮是否真的处置了任务。"""
        for row in self._builds.store.list_open(limit=MAX_POLLS_PER_RUN):
            task = self._workflow.get_task(row.task_id)
            if task is None or task.status in _DEAD_TASK_STATUSES:
                # 任务已经不需要我们了：别再为它轮询。
                self._builds.mark_consumed(row)
                continue
            try:
                settled = await self._builds.poll_or_timeout(row.task_id)
            except BuildError as exc:
                fresh = self._builds.store.get(row.task_id)
                if fresh is not None:
                    self._builds.mark_consumed(fresh)
                await self._fail(task, str(exc))
                return True
            if settled is None:
                continue  # 还没终态，下一轮再来
            await self._resume(task, settled)
            return True
        return False

    async def _resume(self, task: ReviewTask, row: ReviewBuild) -> None:
        task_id = task.task_id
        steps = self._workflow.plan_steps(task_id, list(STEP_KEYS), ACTOR)
        by_key = {step.step_key: step for step in steps}
        settled = False
        try:
            if row.status != "succeeded":
                detail = f"：{row.error}" if row.error else ""
                raise BuildError(f"gp-packer 构建{row.status}{detail}")
            # 权威的 url / size / sha256 现取现用；链接是凭据，不落库。
            link = await self._builds.fetch_link(row)
            self._workflow.fill_artifact(
                task_id,
                artifact_sha256=str(link["sha256"]),
                version_code=row.version_code,
                actor=ACTOR,
            )
            if task.status != "running":
                self._workflow.transition_task(task_id, "running", ACTOR)
            self._settle(by_key, BUILD_STEP_KEY, "succeeded")
            settled = True
            access = self._resolve_access(task)
            await self._drive(task_id, by_key, access, link)
        except Exception as exc:  # noqa: BLE001 —— 统一收敛成一条失败信息
            message = self._scrub(str(exc))
            if not settled:
                self._settle(by_key, BUILD_STEP_KEY, "failed", message)
            self._builds.mark_consumed(row)
            await self._fail(task, message, already_scrubbed=True)
            return
        self._builds.mark_consumed(row)
        self._park(task_id, by_key)
        log.info("review-worker: 任务 %s 构建完成，已续跑到下载校验", task_id)

    async def _fail(
        self,
        task: ReviewTask,
        message: str,
        *,
        already_scrubbed: bool = False,
    ) -> None:
        text = message if already_scrubbed else self._scrub(message)
        log.warning("review-worker: 任务 %s 构建链路失败：%s", task.task_id, text)
        try:
            self._workflow.transition_task(task.task_id, "failed", ACTOR, error=text)
        except Exception:  # noqa: BLE001
            log.exception("review-worker: 任务 %s 落不到 failed", task.task_id)

    # ---------- 步骤状态 ----------

    def _begin(self, by_key: dict[str, ReviewStep], key: str) -> ReviewStep:
        step = by_key[key]
        if step.status == "pending":
            step = self._workflow.update_step(step.step_id, "ready", ACTOR)
        if step.status == "ready":
            step = self._workflow.update_step(step.step_id, "running", ACTOR)
        by_key[key] = step
        return step

    def _settle(
        self, by_key: dict[str, ReviewStep], key: str, status: str, error: str | None = None
    ) -> ReviewStep:
        """把构建步骤收敛到终态（跳过中间态的合法转移）。"""
        step = by_key.get(key)
        if step is None:
            return step
        if step.status == "pending":
            step = self._workflow.update_step(step.step_id, "ready", ACTOR)
        if step.status in ("ready", "awaiting_build"):
            step = self._workflow.update_step(step.step_id, "running", ACTOR)
        if step.status == status:
            return step
        step = self._workflow.update_step(step.step_id, status, ACTOR, error=error)
        by_key[key] = step
        return step
