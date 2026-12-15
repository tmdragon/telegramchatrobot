"""scheduler.yaml 加载与校验。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

import yaml


_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


@dataclass
class BroadcastConfig:
    times: list[str] = field(default_factory=lambda: ["09:00", "18:00"])
    weekdays_only: bool = True
    skip_if_no_change: bool = True
    per_status_thresholds: dict[str, int] = field(default_factory=dict)
    admin_broadcast_chats: list[str] = field(default_factory=list)
    # 0 = 用旧 cron 定时（times + weekdays_only）；>0 = 事件驱动模式：
    # 每 N 分钟 refresh sheet，状态变化立即广播该项目（cron 不再触发）
    refresh_interval_minutes: int = 5
    # === 滞留阈值播报（status -> 滞留小时数；超过这个时间在内部群提醒）===
    stuck_status_hours: dict[str, int] = field(default_factory=dict)
    # 例：{"MAKING": 24, "CLIENT_REVIEW": 24, "WAITING_SUBMIT": 24}
    # 0 = 禁用该项检查
    # === 商店上架监测（SECOND_REVIEW） ===
    store_monitor_interval_minutes: int = 30   # 多长时间扫一次 SECOND_REVIEW 项目
    store_monitor_min_hours: int = 4           # 未上架时下次重试的最短间隔
    store_monitor_max_hours: int = 8           # 最长间隔
    store_monitor_proxy_url: str = ""          # 可选代理（留空=直连）
    # === 在架监控（PUBLISHED 之后周期性检测是否仍可访问）===
    online_check_interval_hours: int = 24      # 多长时间扫一次已发布项目
    online_check_max_attempts: int = 3        # 连续失败多少次才认定下架(谨慎策略)
    online_check_retry_interval_minutes: int = 5 # 失败重试间隔
    online_check_proxy_api_url: str = ""       # 代理池 API endpoint(留空=默认直连)
    online_check_default_country: str = ""     # 默认代理国家/地区(US/JP/IN...;空=不限)
    # === 管理群副本 / 新建订单通知（用户 2026-12-14）===
    # 默认 **False** = 与 2026-12-14 之前完全一致（状态播报只发客户群、
    # 新建订单不单独通知管理群）。打开后：
    #   1) 状态变更播报同时发管理群 + 关联客户群（两条路径都覆盖）；
    #   2) 新建订单往管理群单独发一条通知。
    # 环境变量 CHECKGPROBOT_ADMIN_STATUS_COPY_ENABLED 优先于 yaml。
    admin_status_copy_enabled: bool = False


def _env_flag(name: str) -> bool | None:
    """环境变量里的布尔开关；未设置 / 认不出来返回 None（用 yaml 的值）。"""
    import os

    raw = os.environ.get(name)
    if raw is None:
        return None
    raw = raw.strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def load_scheduler_config(path: Path) -> BroadcastConfig:
    """读 config/scheduler.yaml，返回 BroadcastConfig。

    Raises:
        FileNotFoundError: 文件不存在
        ValueError: times 格式错误 / 缺 broadcast 段
    """
    if not path.exists():
        raise FileNotFoundError(f"Scheduler config not found: {path}")
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    bc = raw.get("broadcast")
    if not isinstance(bc, dict):
        raise ValueError("scheduler.yaml missing 'broadcast:' section")

    times = bc.get("times") or ["09:00", "18:00"]
    if not isinstance(times, list) or not times:
        raise ValueError("broadcast.times must be a non-empty list")
    for t in times:
        if not isinstance(t, str) or not _HHMM_RE.match(t):
            raise ValueError(f"invalid time format: {t!r} (expected HH:MM)")

    # 管理群副本开关：环境变量优先，其次 yaml，缺省 False（= 今天的行为）。
    env_flag = _env_flag("CHECKGPROBOT_ADMIN_STATUS_COPY_ENABLED")
    admin_copy = (
        env_flag if env_flag is not None
        else bool(bc.get("admin_status_copy_enabled", False))
    )

    return BroadcastConfig(
        times=list(times),
        weekdays_only=bool(bc.get("weekdays_only", True)),
        skip_if_no_change=bool(bc.get("skip_if_no_change", True)),
        per_status_thresholds=dict(bc.get("per_status_thresholds") or {}),
        admin_broadcast_chats=list(bc.get("admin_broadcast_chats") or []),
        refresh_interval_minutes=int(bc.get("refresh_interval_minutes", 5)),
        stuck_status_hours=dict(bc.get("stuck_status_hours") or {}),
        store_monitor_interval_minutes=int(bc.get("store_monitor_interval_minutes", 30)),
        store_monitor_min_hours=int(bc.get("store_monitor_min_hours", 4)),
        store_monitor_max_hours=int(bc.get("store_monitor_max_hours", 8)),
        store_monitor_proxy_url=str(bc.get("store_monitor_proxy_url") or ""),
        admin_status_copy_enabled=admin_copy,
    )
