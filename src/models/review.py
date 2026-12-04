"""Data models for the fixed VPS review preparation workflow."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


REVIEW_TASK_STATUSES = frozenset({
    "preparing",
    "waiting_human",
    "completed",
    "failed",
})


@dataclass
class ReviewVps:
    vps_id: str
    label: str
    host: str
    project_id: str
    enabled: bool = True


@dataclass
class ReviewTask:
    task_id: str
    project_id: str
    vps_id: str
    status: str
    source: str
    created_at: datetime
    updated_at: datetime
    error: str | None = None

    def __post_init__(self) -> None:
        if self.status not in REVIEW_TASK_STATUSES:
            raise ValueError(f"invalid review task status: {self.status}")
