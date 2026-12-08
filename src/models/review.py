"""Data models for the fixed VPS review preparation workflow."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


# 任务级状态。旧 prepare 入口继续创建 waiting_human；新发布流从 preparing 起步。
REVIEW_TASK_STATUSES = frozenset({
    "preparing",
    "waiting_human",
    "awaiting_approval",
    # 等 gp-packer 的 AAB 构建结果（回调或轮询），期间 worker 不会重复发起构建。
    "awaiting_build",
    "running",
    "completed",
    "failed",
    "cancelled",
})

# 合法转移：其余组合一律拒绝。
REVIEW_TASK_TRANSITIONS: dict[str, frozenset[str]] = {
    "preparing": frozenset({"running", "awaiting_approval", "waiting_human", "cancelled"}),
    "running": frozenset({
        "awaiting_approval", "awaiting_build", "waiting_human", "completed", "failed", "cancelled",
    }),
    "awaiting_approval": frozenset({"running", "cancelled"}),
    "awaiting_build": frozenset({"running", "failed", "cancelled"}),
    "waiting_human": frozenset({"running", "failed", "cancelled"}),
    "failed": frozenset({"preparing", "running"}),
    "completed": frozenset(),
    "cancelled": frozenset(),
}

REVIEW_TASK_TERMINAL_STATUSES = frozenset({"completed", "cancelled"})

# 「还在跑」的任务状态：worker 正在处理、或在等外部结果/人工审批。
# 同一个项目只要有这样一个任务，就不该再领一条新的（会把同一台 VPS 跑两遍）；
# 反过来，已经停在 waiting_human 等人工上传、或者 failed / cancelled 的历史任务
# **不算**在跑 —— 否则一个项目跑过一次之后就再也建不了新任务。
REVIEW_TASK_IN_FLIGHT_STATUSES = frozenset({
    "preparing",
    "running",
    "awaiting_build",
    "awaiting_approval",
})

REVIEW_STEP_STATUSES = frozenset({
    "pending",
    "ready",
    "running",
    "succeeded",
    "failed",
    "blocked_human",
    "awaiting_approval",
    # 步骤已发起外部构建，在等对方的终态通知。
    "awaiting_build",
    "skipped",
    "cancelled",
})

REVIEW_STEP_TRANSITIONS: dict[str, frozenset[str]] = {
    "pending": frozenset({"ready", "skipped", "cancelled"}),
    "ready": frozenset({"running", "awaiting_approval", "awaiting_build", "blocked_human", "skipped", "cancelled"}),
    "running": frozenset({
        "succeeded", "failed", "awaiting_approval", "awaiting_build", "blocked_human", "cancelled",
    }),
    "awaiting_approval": frozenset({"ready", "running", "cancelled"}),
    "awaiting_build": frozenset({"ready", "running", "failed", "cancelled"}),
    "blocked_human": frozenset({"ready", "running", "failed", "cancelled"}),
    "failed": frozenset({"ready", "running", "cancelled"}),
    "succeeded": frozenset(),
    "skipped": frozenset(),
    "cancelled": frozenset(),
}

REVIEW_APPROVAL_DECISIONS = frozenset({"pending", "approved", "rejected"})


def validate_task_transition(current: str, target: str) -> None:
    """非法转移抛 ValueError；终态不允许再转移。"""
    if current not in REVIEW_TASK_STATUSES:
        raise ValueError(f"invalid review task status: {current}")
    if target not in REVIEW_TASK_STATUSES:
        raise ValueError(f"invalid review task status: {target}")
    if target not in REVIEW_TASK_TRANSITIONS[current]:
        raise ValueError(f"illegal review task transition: {current} -> {target}")


def validate_step_transition(current: str, target: str) -> None:
    if current not in REVIEW_STEP_STATUSES:
        raise ValueError(f"invalid review step status: {current}")
    if target not in REVIEW_STEP_STATUSES:
        raise ValueError(f"invalid review step status: {target}")
    if target not in REVIEW_STEP_TRANSITIONS[current]:
        raise ValueError(f"illegal review step transition: {current} -> {target}")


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
    # 以下为发布流扩展字段；旧 prepare 任务留空。
    idempotency_key: str | None = None
    package_name: str | None = None
    version_code: int | None = None
    target_track: str | None = None
    artifact_sha256: str | None = None

    def __post_init__(self) -> None:
        if self.status not in REVIEW_TASK_STATUSES:
            raise ValueError(f"invalid review task status: {self.status}")


@dataclass
class ReviewStep:
    step_id: str
    task_id: str
    step_key: str
    seq: int
    status: str
    attempt: int = 0
    payload_hash: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    updated_at: datetime | None = None

    def __post_init__(self) -> None:
        if self.status not in REVIEW_STEP_STATUSES:
            raise ValueError(f"invalid review step status: {self.status}")


@dataclass
class ReviewApproval:
    approval_id: str
    task_id: str
    step_key: str
    action: str
    target: str
    request_payload_hash: str
    requested_at: datetime
    requested_by: str
    artifact_sha256: str | None = None
    decided_at: datetime | None = None
    decided_by: str | None = None
    decision: str = "pending"
    note: str | None = None

    def __post_init__(self) -> None:
        if self.decision not in REVIEW_APPROVAL_DECISIONS:
            raise ValueError(f"invalid review approval decision: {self.decision}")


@dataclass
class ReviewAudit:
    """只追加的审计行；没有更新或删除路径。"""
    audit_id: str
    task_id: str
    actor: str
    action: str
    at: datetime
    step_key: str | None = None
    actor_id: str | None = None
    before: str | None = None
    after: str | None = None
    request_id: str | None = None
    error: str | None = None


@dataclass
class ReviewSession:
    session_id: str
    actor: str
    created_at: datetime
    expires_at: datetime
    revoked: bool = False


@dataclass
class ReviewBuild:
    """一次向 gp-packer 发起的 AAB 构建（每个任务最多一条）。

    回调令牌只存 SHA256 哈希；明文只在发起构建时出现在 callback_url 里。
    """

    task_id: str
    appid: str
    build_type: str = "aab"
    build_id: int | None = None
    callback_token_hash: str = ""
    # requested → queued/running（对方状态）→ succeeded/failed/canceled
    status: str = "requested"
    version_code: int | None = None
    artifacts: str | None = None  # JSON 文本：[{"filename": ..., "size": ...}]
    error: str | None = None
    result_received: bool = False  # 终态结果已落库（回调或轮询）
    adopted: bool = False  # 409 领养的构建：回调不会打给我们，只能轮询
    consumed: bool = False  # worker 已按终态结果处置过（续跑或判失败）
    requested_at: datetime | None = None
    updated_at: datetime | None = None
