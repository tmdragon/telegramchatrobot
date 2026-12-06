"""Service for fixed VPS assignments, human driven review tasks and publish task state."""
from __future__ import annotations

import hashlib
import ipaddress
import re
import uuid
from datetime import datetime, timezone

from src.models.review import (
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

_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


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
    def __init__(self, store: Store, cache: ProjectCache):
        self.store = store
        self.cache = cache

    # ---------- 既有 VPS / prepare 流程（行为不变） ----------

    def configure_vps(self, project_id: str, label: str, host: str, enabled: bool = True) -> ReviewVps:
        project_id, label, host = project_id.strip(), label.strip(), host.strip()
        if not project_id or not label or len(label) > 100:
            raise ValueError("project_id and a label of at most 100 characters are required")
        if self.cache.get(project_id) is None:
            raise ReviewWorkflowError(404, f"project {project_id} not found")
        if not _valid_host(host):
            raise ValueError("host must be a hostname or IP address without a URL, path, port, or credentials")
        existing = next((v for v in self.store.list_review_vps(project_id) if v.label == label), None)
        vps = ReviewVps(existing.vps_id if existing else str(uuid.uuid4()), label, host, project_id, enabled)
        self.store.save_review_vps(vps)
        return vps

    def start_task(self, project_id: str, source: str) -> ReviewTask:
        if self.cache.get(project_id) is None:
            raise ReviewWorkflowError(404, f"project {project_id} not found")
        enabled = [v for v in self.store.list_review_vps(project_id) if v.enabled]
        if len(enabled) != 1:
            raise ReviewWorkflowError(409, "project must have exactly one enabled VPS")
        now = datetime.now(timezone.utc)
        task = ReviewTask(str(uuid.uuid4()), project_id, enabled[0].vps_id, "waiting_human", source, now, now)
        self.store.create_review_task(task)
        return task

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


def _valid_host(host: str) -> bool:
    if not host or any(char in host for char in "/@?#[]\\") or any(ch.isspace() for ch in host):
        return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if ":" in host or len(host) > 253 or host.endswith("."):
        return False
    labels = host.split(".")
    return all(_HOST_LABEL_RE.fullmatch(label) for label in labels)
