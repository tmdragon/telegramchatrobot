"""Service for fixed VPS assignments and human driven review preparation tasks."""
from __future__ import annotations

import ipaddress
import re
import uuid
from datetime import datetime, timezone

from src.models.review import ReviewTask, ReviewVps
from src.store.db import Store
from src.web.cache import ProjectCache

_HOST_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")


class ReviewWorkflowError(Exception):
    def __init__(self, status_code: int, detail: str):
        self.status_code = status_code
        self.detail = detail
        super().__init__(detail)


class ReviewWorkflow:
    def __init__(self, store: Store, cache: ProjectCache):
        self.store = store
        self.cache = cache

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
