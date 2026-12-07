"""发布流服务层：幂等、转移守卫、审批哈希绑定、终态裁决、审计只追加。"""
from __future__ import annotations

import pytest

from src.models.project import Project
from src.store.db import Store
from src.web.cache import ProjectCache
from src.web.review_workflow import ReviewWorkflow, ReviewWorkflowError, publish_idempotency_key


@pytest.fixture
def service(tmp_path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    cache = ProjectCache()
    cache.replace([Project(project_id="PRJ-1", project_name="Test project")])
    return ReviewWorkflow(store, cache)


def _new_task(service: ReviewWorkflow, artifact: str = "sha-a", version_code: int = 42):
    task, created = service.start_publish_task(
        "PRJ-1", "com.example.app", version_code, "internal", artifact, "web", "alice", "a1b2c3d4"
    )
    assert created is True
    return task


def test_idempotency_key_is_stable_and_field_sensitive():
    base = publish_idempotency_key("PRJ-1", "com.example.app", 42, "sha-a", "internal")
    assert base == publish_idempotency_key("PRJ-1", "com.example.app", "42", "sha-a", "internal")
    assert base != publish_idempotency_key("PRJ-1", "com.example.app", 43, "sha-a", "internal")
    assert base != publish_idempotency_key("PRJ-1", "com.example.app", 42, "sha-b", "internal")
    assert base != publish_idempotency_key("PRJ-1", "com.example.app", 42, "sha-a", "production")
    assert base != publish_idempotency_key("PRJ-2", "com.example.app", 42, "sha-a", "internal")


def test_same_idempotency_key_returns_the_existing_task(service):
    first = _new_task(service)
    again, created = service.start_publish_task(
        "PRJ-1", "com.example.app", 42, "internal", "sha-a", "web", "bob"
    )
    assert created is False
    assert again.task_id == first.task_id
    assert len(service.store.list_review_tasks("PRJ-1")) == 1


def test_different_artifact_creates_a_second_task(service):
    _new_task(service)
    second, created = service.start_publish_task(
        "PRJ-1", "com.example.app", 42, "internal", "sha-b", "web", "alice"
    )
    assert created is True
    assert len(service.store.list_review_tasks("PRJ-1")) == 2
    assert second.artifact_sha256 == "sha-b"


def test_publish_task_starts_in_preparing_without_a_vps(service):
    task = _new_task(service)
    assert task.status == "preparing"
    assert task.vps_id == ""
    assert task.version_code == 42
    assert task.target_track == "internal"


@pytest.mark.parametrize("version_code", [0, -1, True, "42"])
def test_publish_task_rejects_invalid_version_code(service, version_code):
    with pytest.raises(ValueError):
        service.start_publish_task(
            "PRJ-1", "com.example.app", version_code, "internal", "sha-a", "web", "alice"
        )


def test_publish_task_requires_a_known_project(service):
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.start_publish_task(
            "missing", "com.example.app", 42, "internal", "sha-a", "web", "alice"
        )
    assert excinfo.value.status_code == 404


def test_legacy_prepare_entry_still_creates_waiting_human(service):
    """VPS 现在来自项目数据的 vps_info 列；prepare 入口仍然创建 waiting_human。"""
    from datetime import datetime, timezone

    from src.models.project import Field, Project, SheetView

    service.cache.replace([Project(
        project_id="PRJ-1",
        project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(
                name="VPS虚拟机信息", value="https://host.invalid/remote?key=SECRET",
                column_index=2, row_index=2, recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])
    task = service.start_task("PRJ-1", "telegram")
    assert task.status == "waiting_human"
    assert task.vps_id.startswith("vps-")
    assert task.idempotency_key is None
    stored_vps = service.store.list_review_vps("PRJ-1")[0]
    assert stored_vps.host == ""
    assert "SECRET" not in stored_vps.label


def test_prepare_entry_requires_exactly_one_configured_vps(service):
    from src.models.project import Project

    service.cache.replace([Project(project_id="PRJ-1", project_name="Test project")])
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.start_task("PRJ-1", "telegram")
    assert excinfo.value.status_code == 409


def _project_with_vps_cell(service, value: str):
    from datetime import datetime, timezone

    from src.models.project import Field, Project, SheetView

    service.cache.replace([Project(
        project_id="PRJ-1",
        project_name="Test project",
        sheets=[SheetView(
            spreadsheet_id="ss1",
            sheet_name="项目主表",
            fields=[Field(
                name="VPS虚拟机信息", value=value,
                column_index=2, row_index=2, recognized_as="vps_info",
            )],
            fetched_at=datetime.now(timezone.utc),
        )],
    )])


def test_prepare_entry_rejects_an_expired_share_link(service):
    """链接过期了远程桌面就打不开，任务建了也推不动：直接 409，且不回显单元格内容。"""
    _project_with_vps_cell(
        service,
        "https://host.invalid/remote?key=SECRET 访问密码：PW 链接有效期至：2000-01-01 00:00:00",
    )

    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.start_task("PRJ-1", "telegram")

    assert excinfo.value.status_code == 409
    assert "expired" in excinfo.value.detail
    assert "SECRET" not in excinfo.value.detail
    assert "PW" not in excinfo.value.detail
    assert service.store.list_review_tasks("PRJ-1") == []


def test_prepare_entry_allows_a_cell_without_an_expiry(service):
    """没写有效期 = 未知，不拦：拦截面只覆盖"明确已过期"。"""
    _project_with_vps_cell(service, "https://host.invalid/remote?key=SECRET 访问密码：PW")

    task = service.start_task("PRJ-1", "telegram")

    assert task.status == "waiting_human"


def test_prepare_entry_allows_an_incomplete_cell(service):
    """单元格不完整（缺访问密码）也不拦，由详情页徽章提示。"""
    _project_with_vps_cell(service, "https://host.invalid/remote?key=SECRET")

    task = service.start_task("PRJ-1", "telegram")

    assert task.status == "waiting_human"


def test_manual_vps_configuration_is_gone(service):
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.configure_vps("PRJ-1")
    assert excinfo.value.status_code == 410


def test_illegal_task_transition_is_rejected_and_audited(service):
    task = _new_task(service)
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.transition_task(task.task_id, "completed", "alice")
    assert excinfo.value.status_code == 409
    assert service.get_task(task.task_id).status == "preparing"
    actions = [entry.action for entry in service.list_audit(task.task_id)]
    assert "task_transition_rejected" in actions


def test_legal_task_transition_is_recorded_with_before_and_after(service):
    task = _new_task(service)
    moved = service.transition_task(task.task_id, "running", "alice", "a1b2c3d4", request_id="req-1")
    assert moved.status == "running"
    entry = service.list_audit(task.task_id)[-1]
    assert (entry.action, entry.before, entry.after) == ("task_transition", "preparing", "running")
    assert entry.actor == "alice"
    assert entry.request_id == "req-1"


def test_planning_steps_is_idempotent(service):
    task = _new_task(service)
    first = service.plan_steps(task.task_id, ["resolve_inputs", "commit"], "alice")
    second = service.plan_steps(task.task_id, ["resolve_inputs", "commit"], "alice")
    assert [step.step_id for step in first] == [step.step_id for step in second]
    assert [step.step_key for step in second] == ["resolve_inputs", "commit"]
    assert all(step.status == "pending" for step in second)


def test_step_attempt_only_counts_real_entries_into_running(service):
    task = _new_task(service)
    step = service.plan_steps(task.task_id, ["bundles_upload"], "alice")[0]
    service.update_step(step.step_id, "ready", "alice")
    started = service.update_step(step.step_id, "running", "alice")
    assert started.attempt == 1
    assert started.started_at is not None
    repeated = service.update_step(step.step_id, "running", "alice")
    assert repeated.attempt == 1


def test_step_transition_guards_and_audits_rejections(service):
    task = _new_task(service)
    step = service.plan_steps(task.task_id, ["commit"], "alice")[0]
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.update_step(step.step_id, "succeeded", "alice")
    assert excinfo.value.status_code == 409
    assert service.store.get_review_step(step.step_id).status == "pending"
    assert "step_transition_rejected" in [e.action for e in service.list_audit(task.task_id)]


def test_approval_request_moves_task_to_awaiting_approval(service):
    task = _new_task(service)
    service.transition_task(task.task_id, "running", "alice")
    approval = service.request_approval(
        task.task_id, "commit", "commit", "com.example.app:42:internal", "payload-1", "alice"
    )
    assert approval.decision == "pending"
    assert approval.artifact_sha256 == "sha-a"
    assert service.get_task(task.task_id).status == "awaiting_approval"


def test_repeated_approval_request_reuses_the_pending_one(service):
    task = _new_task(service)
    first = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    second = service.request_approval(task.task_id, "commit", "commit", "target", "payload-2", "alice")
    assert second.approval_id == first.approval_id
    assert second.request_payload_hash == "payload-1"
    assert len(service.list_approvals(task.task_id)) == 1


def test_approval_request_on_a_terminal_task_leaves_no_orphan_approval(service):
    task = _new_task(service)
    service.transition_task(task.task_id, "cancelled", "alice")
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    assert excinfo.value.status_code == 409
    assert service.list_approvals(task.task_id) == []
    assert "approval_request_rejected" in [e.action for e in service.list_audit(task.task_id)]


def test_approving_moves_task_to_running_and_records_the_session_actor(service):
    task = _new_task(service)
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    decided = service.decide_approval(approval.approval_id, "carol", "approved", "ok", "c0ffee00")
    assert decided.decision == "approved"
    assert decided.decided_by == "carol"
    assert decided.decided_at is not None
    assert service.get_task(task.task_id).status == "running"
    entry = service.list_audit(task.task_id)[-1]
    assert entry.action == "task_transition"
    assert entry.actor == "carol"


def test_rejecting_cancels_the_task(service):
    task = _new_task(service)
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    service.decide_approval(approval.approval_id, "carol", "rejected", "not now")
    task = service.get_task(task.task_id)
    assert task.status == "cancelled"
    assert task.error == "approval rejected"


def test_approval_is_invalidated_when_the_artifact_changes(service):
    task = _new_task(service)
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    current = service.get_task(task.task_id)
    current.artifact_sha256 = "sha-b"
    service.store.update_review_task(current)

    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.decide_approval(approval.approval_id, "carol", "approved")
    assert excinfo.value.status_code == 409
    assert service.store.get_review_approval(approval.approval_id).decision == "pending"
    assert service.get_task(task.task_id).status == "awaiting_approval"
    assert "approval_invalidated" in [e.action for e in service.list_audit(task.task_id)]


def test_approval_is_invalidated_when_the_step_payload_changes(service):
    task = _new_task(service)
    step = service.plan_steps(task.task_id, ["commit"], "alice")[0]
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    service.update_step(step.step_id, "ready", "alice", payload_hash="payload-2")

    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.decide_approval(approval.approval_id, "carol", "approved")
    assert excinfo.value.status_code == 409
    assert service.store.get_review_approval(approval.approval_id).decision == "pending"
    assert service.get_task(task.task_id).status == "awaiting_approval"


def test_an_approval_cannot_be_decided_twice(service):
    task = _new_task(service)
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    service.decide_approval(approval.approval_id, "carol", "approved")
    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.decide_approval(approval.approval_id, "carol", "rejected")
    assert excinfo.value.status_code == 409
    assert service.store.get_review_approval(approval.approval_id).decision == "approved"


def test_a_finalised_task_accepts_no_further_decisions(service):
    task = _new_task(service)
    first = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    second = service.request_approval(task.task_id, "data_safety", "declare", "target", "payload-2", "alice")
    service.decide_approval(first.approval_id, "carol", "rejected")
    assert service.get_task(task.task_id).status == "cancelled"

    with pytest.raises(ReviewWorkflowError) as excinfo:
        service.decide_approval(second.approval_id, "carol", "approved")
    assert excinfo.value.status_code == 409
    assert service.store.get_review_approval(second.approval_id).decision == "pending"


def test_decision_must_be_approved_or_rejected(service):
    task = _new_task(service)
    approval = service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    with pytest.raises(ValueError):
        service.decide_approval(approval.approval_id, "carol", "pending")


def test_audit_only_grows_and_never_shrinks(service):
    task = _new_task(service)
    service.transition_task(task.task_id, "running", "alice")
    before = [entry.audit_id for entry in service.list_audit(task.task_id)]
    service.request_approval(task.task_id, "commit", "commit", "target", "payload-1", "alice")
    after = [entry.audit_id for entry in service.list_audit(task.task_id)]
    assert after[: len(before)] == before
    assert len(after) > len(before)
    assert len(set(after)) == len(after)


def test_audit_never_stores_the_api_key_or_a_token(service):
    task = _new_task(service)
    entries = service.list_audit(task.task_id)
    dumped = " ".join(
        f"{e.actor} {e.action} {e.before} {e.after} {e.error} {e.request_id}" for e in entries
    )
    assert "correct-token" not in dumped
    assert "Bearer" not in dumped
