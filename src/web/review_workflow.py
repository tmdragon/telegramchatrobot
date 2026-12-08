"""Service for fixed VPS assignments, human driven review tasks and publish task state."""
from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone

from src.models.review import (
    REVIEW_TASK_IN_FLIGHT_STATUSES,
    REVIEW_TASK_TERMINAL_STATUSES,
    ReviewApproval,
    ReviewAudit,
    ReviewStep,
    ReviewTask,
    ReviewVps,
    validate_step_transition,
    validate_task_transition,
)
from src.store.db import Store
from src.web.cache import ProjectCache

VPS_LABEL = "项目 VPS"


def _machine_expired(machine: dict) -> bool:
    """机器的分享链接是否**明确**已过期（没写有效期 = 未知，不拦）。"""
    raw = machine.get("expires_at")
    if not raw:
        return False
    try:
        expires = datetime.fromisoformat(raw)
    except ValueError:
        return False
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) >= expires


class ReviewWorkflowError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


def publish_idempotency_key(
    project_id: str,
    package_name: str,
    version_code: int | str,
    artifact_sha256: str,
    target_track: str,
) -> str:
    raw = "|".join(
        str(part) for part in (project_id, package_name, version_code, artifact_sha256, target_track)
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ReviewWorkflow:
    def __init__(self, store: Store, cache: ProjectCache, machines=None):
        self.store = store
        self.cache = cache
        # VPS 机器表（唯一来源）。None = 没接，退回读表格里的 vps_info 列。
        self.machines = machines

    # ---------- 既有 prepare 流程（VPS 改由项目数据提供） ----------

    def configure_vps(self, project_id: str, label: str = VPS_LABEL, enabled: bool = True) -> ReviewVps:
        """VPS 不再手工录入：来源是项目表里的 vps_info 列。"""
        raise ReviewWorkflowError(410, "VPS is configured in project data")

    def start_task(self, project_id: str, source: str) -> ReviewTask:
        project = self.cache.get(project_id)
        if project is None:
            raise ReviewWorkflowError(404, f"project {project_id} not found")
        # 机器表是唯一来源：项目必须**恰好绑定一台**可用机器。
        if self.machines is not None:
            bound = [
                m for m in self.machines.machines_of_project(project_id)
                if m and m["enabled"] and not m["deleted"]
            ]
            if len(bound) != 1:
                raise ReviewWorkflowError(
                    409, "project must be bound to exactly one VPS machine (see /vps)"
                )
            machine = bound[0]
            if _machine_expired(machine):
                raise ReviewWorkflowError(
                    409, "VPS share link has expired; update it in VPS 管理"
                )
            vps_id = machine["machine_id"]
        else:
            # 兼容：没接机器表时仍按表格里的 vps_info 列判定（老部署/单测）。
            configured = [
                field
                for sheet in project.sheets
                for field in sheet.fields
                if field.recognized_as == "vps_info" and str(field.value or "").strip()
            ]
            if len(configured) != 1:
                raise ReviewWorkflowError(409, "project must have exactly one configured VPS")
            field = configured[0]
            if self._vps_share_link_expired(field.value):
                raise ReviewWorkflowError(
                    409, "VPS share link has expired; update vps_info in the project sheet"
                )
            identity = f"{project_id}:{field.name}:{field.column_index}"
            vps_id = "vps-" + hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
        # 已有任务在跑就不要再排一条：同一台 VPS 跑两遍没有意义。
        # 已经有「排队中」（零步骤 + waiting_human）的任务则直接复用它 —— 重复点
        # 「创建任务」不该堆出一串任务。
        # 同项目已有任务在跑时**不拦**：新任务照样建出来排队，等前一条跑完由 worker
        # 自动领取（worker 的领取规则是「同项目有任务正在跑才跳过」）。
        existing = self.store.list_review_tasks(project_id)
        pending = [
            other
            for other in existing
            if other.status == "waiting_human"
            and not self.store.list_review_steps(other.task_id)
        ]
        if pending:
            pending.sort(key=lambda task: task.created_at)
            return pending[0]
        # host 留空：凭据只留在机器表 / 项目数据里，不复制进 review_vps。
        self.store.save_review_vps(ReviewVps(vps_id, VPS_LABEL, "", project_id, True))
        now = datetime.now(timezone.utc)
        task = ReviewTask(str(uuid.uuid4()), project_id, vps_id, "waiting_human", source, now, now)
        self.store.create_review_task(task)
        return task

    @staticmethod
    def _vps_share_link_expired(value) -> bool:
        """单元格里的分享链接是否**明确**已过期；未知或解析不了都返回 False（不拦）。"""
        from src.web.vps_info import VpsInfoError, is_expired, parse_vps_info

        try:
            return is_expired(parse_vps_info(value)) is True
        except VpsInfoError:
            return False

    def has_in_flight_task(self, project_id: str, *, exclude_task_id: str | None = None) -> bool:
        """该项目是否有任务正在跑（worker 在处理 / 在等构建结果或审批）。

        用来告诉调用方「刚建的任务是排队等前一条」，而不是让人以为创建失败。
        """
        return any(
            other.task_id != exclude_task_id
            and other.status in REVIEW_TASK_IN_FLIGHT_STATUSES
            for other in self.store.list_review_tasks(project_id)
        )

    def get_task(self, task_id: str) -> ReviewTask | None:
        return self.store.get_review_task(task_id)

    # ---------- 发布任务（幂等） ----------

    def start_publish_task(
        self,
        project_id: str,
        package_name: str,
        version_code: int,
        target_track: str,
        artifact_sha256: str,
        source: str,
        actor: str,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> tuple[ReviewTask, bool]:
        """返回 (task, created)。同幂等键重复调用返回已有任务。"""
        project_id = project_id.strip()
        package_name = package_name.strip()
        target_track = target_track.strip()
        artifact_sha256 = artifact_sha256.strip()
        if not project_id or not package_name or not target_track or not artifact_sha256:
            raise ValueError("project_id, package_name, target_track and artifact_sha256 are required")
        if not isinstance(version_code, int) or isinstance(version_code, bool) or version_code <= 0:
            raise ValueError("version_code must be a positive integer")
        if self.cache.get(project_id) is None:
            raise ReviewWorkflowError(404, f"project {project_id} not found")

        key = publish_idempotency_key(project_id, package_name, version_code, artifact_sha256, target_track)
        existing = self.store.get_review_task_by_idempotency_key(key)
        if existing is not None:
            return existing, False

        now = datetime.now(timezone.utc)
        # 发布流不绑定 VPS：vps_id 留空字符串（列 NOT NULL）。
        task = ReviewTask(
            str(uuid.uuid4()), project_id, "", "preparing", source, now, now,
            idempotency_key=key, package_name=package_name, version_code=version_code,
            target_track=target_track, artifact_sha256=artifact_sha256,
        )
        self.store.create_review_task(task)
        self._audit(task.task_id, None, actor, "task_created", actor_id,
                    after=task.status, request_id=request_id)
        return task, True

    # ---------- 状态转移 ----------

    def transition_task(
        self,
        task_id: str,
        new_status: str,
        actor: str,
        actor_id: str | None = None,
        error: str | None = None,
        request_id: str | None = None,
    ) -> ReviewTask:
        task = self.store.get_review_task(task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        before = task.status
        try:
            validate_task_transition(before, new_status)
        except ValueError as exc:
            self._audit(task_id, None, actor, "task_transition_rejected", actor_id,
                        before=before, after=new_status, request_id=request_id, error=str(exc))
            raise ReviewWorkflowError(409, str(exc)) from exc
        task.status = new_status
        task.updated_at = datetime.now(timezone.utc)
        if error is not None:
            task.error = error
        self.store.update_review_task(task)
        self._audit(task_id, None, actor, "task_transition", actor_id, before=before,
                    after=new_status, request_id=request_id)
        return task

    # ---------- 步骤 ----------

    def reset_failed_steps(
        self,
        task_id: str,
        actor: str,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> list[str]:
        """把任务里所有「没完成」的步骤拨回可继续执行的状态，返回被重置的 step_key。

        只允许对 ``failed`` 任务调用。已 ``succeeded`` / ``skipped`` 的步骤**不动**
        （它们是终点态，不能也不该回退）—— 重试因此是「从失败那一步接着跑」，
        不会重跑已经完成的步骤。

        Raises:
            ReviewWorkflowError: 任务不是 failed / 没有未完成步骤 / 还有步骤在 running。
        """
        task = self.store.get_review_task(task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        if task.status != "failed":
            raise ReviewWorkflowError(409, f"only failed tasks can be retried (task is {task.status})")
        steps = sorted(self.store.list_review_steps(task_id), key=lambda s: (s.seq, s.step_id))
        incomplete = [s for s in steps if s.status not in ("succeeded", "skipped")]
        if not incomplete:
            raise ReviewWorkflowError(409, "task has no incomplete step to retry")
        running = [s.step_key for s in incomplete if s.status == "running"]
        if running:
            raise ReviewWorkflowError(409, f"step still running: {', '.join(running)}")
        reset: list[str] = []
        for step in incomplete:
            if step.status == "pending":
                continue  # 本来就是待执行，不用动
            # failed / awaiting_build / awaiting_approval / blocked_human → ready 都合法
            self.update_step(step.step_id, "ready", actor, actor_id, request_id=request_id)
            reset.append(step.step_key)
        return reset

    def fill_artifact(
        self,
        task_id: str,
        *,
        artifact_sha256: str | None = None,
        version_code: int | None = None,
        actor: str = "",
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> ReviewTask:
        """把构建产物的权威信息填回任务（不改状态）。

        下载链接是凭据，**不写进任务**——只落 sha256 与版本号。
        """
        task = self.store.get_review_task(task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        if artifact_sha256 is not None:
            task.artifact_sha256 = artifact_sha256
        if version_code is not None:
            task.version_code = version_code
        task.updated_at = datetime.now(timezone.utc)
        self.store.update_review_task(task)
        self._audit(task_id, None, actor, "task_artifact_filled", actor_id,
                    after=f"version_code={task.version_code}", request_id=request_id)
        return task

    def plan_steps(
        self,
        task_id: str,
        step_keys: list[str],
        actor: str,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> list[ReviewStep]:
        task = self.store.get_review_task(task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        existing = {step.step_key for step in self.store.list_review_steps(task_id)}
        created: list[ReviewStep] = []
        for seq, step_key in enumerate(step_keys, start=1):
            if step_key in existing:
                continue
            step = ReviewStep(str(uuid.uuid4()), task_id, step_key, seq, "pending",
                              updated_at=datetime.now(timezone.utc))
            self.store.create_review_step(step)
            created.append(step)
        if created:
            self._audit(task_id, None, actor, "steps_planned", actor_id,
                        after=",".join(step.step_key for step in created), request_id=request_id)
        return self.store.list_review_steps(task_id)

    def update_step(
        self,
        step_id: str,
        new_status: str,
        actor: str,
        actor_id: str | None = None,
        payload_hash: str | None = None,
        error: str | None = None,
        request_id: str | None = None,
    ) -> ReviewStep:
        step = self.store.get_review_step(step_id)
        if step is None:
            raise ReviewWorkflowError(404, "step not found")
        before = step.status
        if new_status != before:
            try:
                validate_step_transition(before, new_status)
            except ValueError as exc:
                self._audit(step.task_id, step.step_key, actor, "step_transition_rejected", actor_id,
                            before=before, after=new_status, request_id=request_id, error=str(exc))
                raise ReviewWorkflowError(409, str(exc)) from exc
        now = datetime.now(timezone.utc)
        step.status = new_status
        step.updated_at = now
        if payload_hash is not None:
            step.payload_hash = payload_hash
        if error is not None:
            step.error = error
        if new_status == "running" and before != "running":
            # 只有真正进入 running 才算一次新的尝试；同状态重复上报不增加计数。
            step.attempt += 1
            if step.started_at is None:
                step.started_at = now
        if new_status in {"succeeded", "failed", "skipped", "cancelled"}:
            step.finished_at = now
        self.store.update_review_step(step)
        self._audit(step.task_id, step.step_key, actor, "step_transition", actor_id,
                    before=before, after=new_status, request_id=request_id, error=error)
        return step

    def list_steps(self, task_id: str) -> list[ReviewStep]:
        return self.store.list_review_steps(task_id)

    # ---------- 审批 ----------

    def request_approval(
        self,
        task_id: str,
        step_key: str,
        action: str,
        target: str,
        request_payload_hash: str,
        requested_by: str,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> ReviewApproval:
        task = self.store.get_review_task(task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        if not step_key or not action or not target or not request_payload_hash:
            raise ValueError("step_key, action, target and request_payload_hash are required")
        pending = self.store.get_pending_review_approval(task_id, step_key)
        if pending is not None:
            return pending
        # 先确认任务能进入 awaiting_approval，避免留下没人能裁决的孤儿审批。
        if task.status != "awaiting_approval":
            try:
                validate_task_transition(task.status, "awaiting_approval")
            except ValueError as exc:
                self._audit(task_id, step_key, requested_by, "approval_request_rejected", actor_id,
                            before=task.status, after="awaiting_approval",
                            request_id=request_id, error=str(exc))
                raise ReviewWorkflowError(409, str(exc)) from exc
        approval = ReviewApproval(
            str(uuid.uuid4()), task_id, step_key, action, target, request_payload_hash,
            datetime.now(timezone.utc), requested_by, artifact_sha256=task.artifact_sha256,
        )
        self.store.create_review_approval(approval)
        self._audit(task_id, step_key, requested_by, "approval_requested", actor_id,
                    after=f"{action}:{target}", request_id=request_id)
        if task.status != "awaiting_approval":
            self.transition_task(task_id, "awaiting_approval", requested_by, actor_id,
                                 request_id=request_id)
        return approval

    def decide_approval(
        self,
        approval_id: str,
        decided_by: str,
        decision: str,
        note: str | None = None,
        actor_id: str | None = None,
        request_id: str | None = None,
    ) -> ReviewApproval:
        if decision not in {"approved", "rejected"}:
            raise ValueError("decision must be approved or rejected")
        approval = self.store.get_review_approval(approval_id)
        if approval is None:
            raise ReviewWorkflowError(404, "approval not found")
        if approval.decision != "pending":
            raise ReviewWorkflowError(409, f"approval already decided: {approval.decision}")

        task = self.store.get_review_task(approval.task_id)
        if task is None:
            raise ReviewWorkflowError(404, "task not found")
        # 任务已终结（完成或取消）后不再接受裁决，避免对已作废的任务补批。
        if task.status in REVIEW_TASK_TERMINAL_STATUSES:
            self._audit(task.task_id, approval.step_key, decided_by, "approval_decision_rejected",
                        actor_id, before=task.status, request_id=request_id,
                        error=f"task already {task.status}")
            raise ReviewWorkflowError(409, f"task is already {task.status}")

        # 审批绑定产物与请求体：任一变化即失效，任务保持等待审批。
        if approval.artifact_sha256 != task.artifact_sha256:
            self._audit(task.task_id, approval.step_key, decided_by, "approval_invalidated", actor_id,
                        before=approval.artifact_sha256, after=task.artifact_sha256,
                        request_id=request_id, error="artifact changed since approval was requested")
            raise ReviewWorkflowError(409, "approval no longer matches the current artifact")
        step = next(
            (s for s in self.store.list_review_steps(task.task_id) if s.step_key == approval.step_key),
            None,
        )
        if step is not None and step.payload_hash and step.payload_hash != approval.request_payload_hash:
            self._audit(task.task_id, approval.step_key, decided_by, "approval_invalidated", actor_id,
                        before=approval.request_payload_hash, after=step.payload_hash,
                        request_id=request_id, error="request payload changed since approval was requested")
            raise ReviewWorkflowError(409, "approval no longer matches the current request payload")

        decided = self.store.decide_review_approval(
            approval_id, decided_by, decision, datetime.now(timezone.utc), note
        )
        self._audit(task.task_id, approval.step_key, decided_by, f"approval_{decision}", actor_id,
                    after=approval.target, request_id=request_id)
        if decision == "approved":
            if task.status == "awaiting_approval":
                self.transition_task(task.task_id, "running", decided_by, actor_id,
                                     request_id=request_id)
        else:
            if task.status == "awaiting_approval":
                self.transition_task(task.task_id, "cancelled", decided_by, actor_id,
                                     error="approval rejected", request_id=request_id)
        return decided

    def list_approvals(self, task_id: str) -> list[ReviewApproval]:
        return self.store.list_review_approvals(task_id)

    def list_audit(self, task_id: str, limit: int = 200) -> list[ReviewAudit]:
        return self.store.list_review_audit(task_id, limit)

    # ---------- 内部 ----------

    def _audit(
        self,
        task_id: str,
        step_key: str | None,
        actor: str,
        action: str,
        actor_id: str | None = None,
        before: str | None = None,
        after: str | None = None,
        request_id: str | None = None,
        error: str | None = None,
    ) -> None:
        self.store.append_review_audit(
            ReviewAudit(
                str(uuid.uuid4()), task_id, actor, action, datetime.now(timezone.utc),
                step_key=step_key, actor_id=actor_id, before=before, after=after,
                request_id=request_id, error=error,
            )
        )
