"""机器分享链接的有效期标记（列表展示用）。

标记规则（展示用，不参与占用判定）：

- ``expired``：已过期 → 红色
- ``soon``：3 天内到期 → 黄色提醒
- ``ok``：还有 3 天以上 → 正常
- ``unknown``：机器表里没记录有效期 → 显示「未记录」

「过期」只影响展示与建任务/续跑时的拦截，**不等于机器被删除**。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any, Optional

SOON_SECONDS = 3 * 24 * 3600


def _parse(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw)
    except (TypeError, ValueError):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value


def expiry_state(raw: Optional[str], *, now: Optional[datetime] = None) -> dict[str, Any]:
    """返回 ``{"state", "text", "seconds_left"}``。``raw`` 是机器表里的 ISO8601。"""
    expires = _parse(raw)
    if expires is None:
        return {"state": "unknown", "text": "未记录", "seconds_left": None}
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    seconds_left = int((expires - current).total_seconds())
    if seconds_left <= 0:
        return {"state": "expired", "text": f"已过期 {_days(-seconds_left)}", "seconds_left": seconds_left}
    if seconds_left <= SOON_SECONDS:
        return {"state": "soon", "text": f"快过期 · 剩 {_days(seconds_left)}", "seconds_left": seconds_left}
    return {"state": "ok", "text": f"剩 {_days(seconds_left)}", "seconds_left": seconds_left}


def _days(seconds: int) -> str:
    days = seconds // 86400
    if days >= 1:
        return f"{days} 天"
    hours = max(1, seconds // 3600)
    return f"{hours} 小时"


def is_expired(raw: Optional[str], *, now: Optional[datetime] = None) -> bool:
    return expiry_state(raw, now=now)["state"] == "expired"
