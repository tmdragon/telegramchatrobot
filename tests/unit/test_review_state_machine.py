"""状态机与存储层守卫：转移矩阵、幂等列、只追加审计。"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import pytest

from src.models.review import (
    REVIEW_TASK_STATUSES,
    REVIEW_TASK_TRANSITIONS,
    ReviewTask,
    validate_step_transition,
    validate_task_transition,
)
from src.store.db import Store

NOW = datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc)


def _task(status: str = "preparing", **kwargs) -> ReviewTask:
    return ReviewTask("task-1", "PRJ-1", "", status, "web", NOW, NOW, **kwargs)


def _store(tmp_path) -> Store:
    store = Store(tmp_path / "review.db")
    store.init_schema()
    return store


def test_every_task_status_has_a_transition_entry():
    assert set(REVIEW_TASK_TRANSITIONS) == set(REVIEW_TASK_STATUSES)


def test_legal_task_transitions_pass():
    validate_task_transition("preparing", "running")
    validate_task_transition("running", "awaiting_approval")
    validate_task_transition("awaiting_approval", "running")
    validate_task_transition("waiting_human", "running")
    validate_task_transition("failed", "preparing")


@pytest.mark.parametrize("current,target", [
    ("preparing", "completed"),
    ("preparing", "failed"),
    ("running", "preparing"),
    ("awaiting_approval", "completed"),
    ("awaiting_approval", "failed"),
    ("waiting_human", "completed"),
    ("completed", "running"),
    ("cancelled", "preparing"),
])
def test_illegal_task_transitions_are_rejected(current, target):
    with pytest.raises(ValueError):
        validate_task_transition(current, target)


def test_unknown_statuses_are_rejected():
    with pytest.raises(ValueError):
        validate_task_transition("preparing", "done")
    with pytest.raises(ValueError):
        validate_task_transition("done", "running")


def test_step_transitions_reject_terminal_and_skipping_states():
    validate_step_transition("pending", "ready")
    validate_step_transition("running", "succeeded")
    for current, target in (
        ("succeeded", "running"),
        ("skipped", "ready"),
        ("cancelled", "pending"),
        ("pending", "succeeded"),
    ):
        with pytest.raises(ValueError):
            validate_step_transition(current, target)


def test_store_update_rejects_illegal_transition_and_keeps_status(tmp_path):
    store = _store(tmp_path)
    store.create_review_task(_task("preparing"))
    with pytest.raises(ValueError):
        store.update_review_task(_task("completed"))
    assert store.get_review_task("task-1").status == "preparing"


def test_store_update_allows_field_changes_without_status_change(tmp_path):
    store = _store(tmp_path)
    store.create_review_task(_task("preparing"))
    store.update_review_task(_task("preparing", artifact_sha256="sha-1", package_name="com.example.app"))
    stored = store.get_review_task("task-1")
    assert stored.status == "preparing"
    assert stored.artifact_sha256 == "sha-1"
    assert stored.package_name == "com.example.app"


def test_store_update_unknown_task_raises(tmp_path):
    store = _store(tmp_path)
    with pytest.raises(ValueError):
        store.update_review_task(_task("preparing"))


def test_old_database_gets_new_columns_and_reads_defaults(tmp_path):
    db = tmp_path / "legacy.db"
    conn = sqlite3.connect(db)
    conn.execute(
        """CREATE TABLE review_task (
             task_id TEXT PRIMARY KEY, project_id TEXT NOT NULL, vps_id TEXT NOT NULL,
             status TEXT NOT NULL, source TEXT NOT NULL, created_at TEXT NOT NULL,
             updated_at TEXT NOT NULL, error TEXT)"""
    )
    conn.execute(
        "INSERT INTO review_task VALUES ('old','PRJ-1','vps-1','waiting_human','telegram',"
        "'2026-12-04T09:30:00+08:00','2026-12-04T09:30:00+08:00',NULL)"
    )
    conn.commit()
    conn.close()

    store = Store(db)
    store.init_schema()
    task = store.get_review_task("old")
    assert task.status == "waiting_human"
    assert task.package_name is None
    assert task.artifact_sha256 is None
    assert task.idempotency_key is None


def test_store_exposes_no_audit_mutation_methods(tmp_path):
    store = _store(tmp_path)
    for name in ("update_review_audit", "delete_review_audit", "replace_review_audit"):
        assert not hasattr(store, name)
