from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.models.review import ReviewTask, ReviewVps
from src.store.db import Store


def test_review_vps_can_be_saved_and_filtered_by_project(tmp_path: Path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    vps = ReviewVps("vps-1", "Review machine", "192.0.2.10", "PRJ-1")
    store.save_review_vps(vps)
    store.save_review_vps(ReviewVps("vps-2", "Other", "192.0.2.11", "PRJ-2", False))

    assert store.list_review_vps() == [vps, ReviewVps("vps-2", "Other", "192.0.2.11", "PRJ-2", False)]
    assert store.list_review_vps("PRJ-1") == [vps]


def test_review_task_round_trips_status_source_and_timezone_timestamps(tmp_path: Path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    created = datetime(2026, 12, 4, 9, 30, tzinfo=timezone(timedelta(hours=8)))
    updated = created + timedelta(minutes=15)
    task = ReviewTask("task-1", "PRJ-1", "vps-1", "waiting_human", "telegram", created, updated)

    store.create_review_task(task)

    assert store.get_review_task("task-1") == task
    assert store.list_review_tasks("PRJ-1") == [task]
    assert store.list_review_tasks("PRJ-2") == []


def test_review_task_rejects_unknown_status(tmp_path: Path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    now = datetime.now(timezone.utc)
    with pytest.raises(ValueError, match="status"):
        ReviewTask("task-1", "PRJ-1", "vps-1", "running", "web", now, now)


def test_review_schema_initialization_is_repeatable(tmp_path: Path):
    store = Store(tmp_path / "review.db")
    store.init_schema()
    store.init_schema()

    assert store.list_review_vps() == []
    assert store.list_review_tasks() == []
