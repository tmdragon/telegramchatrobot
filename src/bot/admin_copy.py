"""管理群副本的开关与「一次变化恰好一条」登记。

用户 2026-12-14 拍板：状态变更播报**管理群和关联客户群都发**；新建订单另外往
管理群发一条通知（新建完要通知美术和技术开工）。

本模块只做三件事，**不碰任何既有告警通道**（notify_alerts.admin_targets /
status_broadcast._alert_admin / broadcast._alert_admin 一行不动）：

1. :func:`is_enabled` —— 开关。默认 **关闭**，关掉后行为与 2026-12-14 之前
   完全一致。来源优先级：显式注入的属性（BroadcastSvc / app.state）→
   ``app.state.broadcast_cfg.admin_status_copy_enabled``（scheduler.yaml）→
   环境变量 ``CHECKGPROBOT_ADMIN_STATUS_COPY_ENABLED``。
2. :func:`claim` / :func:`mark_covered` —— 「一次变化恰好一条」。
   同一条变化在待播队列里可能被重试好几轮（映射没写好、发送失败重新排队），
   管理群副本只认领一次；新建通知已经承担了管理群那一份时，用
   :func:`mark_covered` 告诉随后的状态播报「这条变化管理群已经有了」。
3. :func:`new_order_notified` / :func:`mark_new_order_notified` —— 新建通知按
   project_id 去重（同一订单重复提交/重试只发一条）。

登记都是**进程内**的：重启后清空，与 ``src/web/broadcast_dedup.py`` 同一口径。
"""
from __future__ import annotations

import logging
import os
import threading
from typing import Any, Optional

log = logging.getLogger(__name__)

ENV_FLAG = "CHECKGPROBOT_ADMIN_STATUS_COPY_ENABLED"

_lock = threading.Lock()
# project_id -> 管理群副本已认领（= 已尝试发送）的状态码
_last_claimed: dict[str, str] = {}
# project_id -> 本进程最后一次观察到的状态码
_last_seen: dict[str, str] = {}
# 已发过「新建订单通知」的 project_id
_new_order: set[str] = set()


def _code(value: Any) -> Optional[str]:
    """状态任意表示（StatusCode / 枚举值 / 表格原文）→ StatusCode.value。"""
    if value is None:
        return None
    raw = getattr(value, "value", value)
    if not isinstance(raw, str):
        return None
    from src.models.status import normalize  # 延迟导入：避免模块级循环依赖

    code = normalize(raw)
    return code.value if code is not None else None


def _bool_attr(obj: Any, name: str) -> Optional[bool]:
    value = getattr(obj, name, None)
    return value if isinstance(value, bool) else None


def _env_flag() -> Optional[bool]:
    raw = os.environ.get(ENV_FLAG)
    if raw is None:
        return None
    raw = raw.strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return None


def is_enabled(*, app: Any = None, svc: Any = None) -> bool:
    """管理群副本 / 新建通知的总开关。默认 False。"""
    candidates: list[Optional[bool]] = []
    if svc is not None:
        candidates.append(_bool_attr(svc, "admin_status_copy_enabled"))
    if app is not None:
        state = getattr(app, "state", None)
        if state is not None:
            candidates.append(_bool_attr(state, "admin_status_copy_enabled"))
            candidates.append(
                _bool_attr(getattr(state, "broadcast_cfg", None), "admin_status_copy_enabled")
            )
    for flag in candidates:
        if flag is not None:
            return flag
    env = _env_flag()
    return bool(env) if env is not None else False


def admin_targets(app: Any) -> list[str]:
    """管理群 chat_id 列表（只取 admin_broadcast_chats，不回退管理员私聊）。

    私聊那条是**告警**通道，副本与新建通知都只发管理群。
    """
    out: list[str] = []
    state = getattr(app, "state", None)
    for cid in getattr(state, "admin_broadcast_chats", None) or []:
        cid = str(cid).strip()
        if cid and cid not in out:
            out.append(cid)
    return out


def claim(project_id: str, status: Any) -> bool:
    """这条变化的管理群副本是否该由调用方来发（认领即消耗，只认一次）。

    判据与 broadcast_dedup 同构：上次认领的状态 == 本次状态，且这期间没有
    观察到过别的状态 → 视为同一条变化的重试，返回 False；否则认领并返回 True。
    """
    code = _code(status)
    if not project_id or code is None:
        return False
    with _lock:
        if _last_claimed.get(project_id) == code and _last_seen.get(project_id) == code:
            return False
        _last_claimed[project_id] = code
        _last_seen[project_id] = code
        return True


def mark_covered(project_id: str, status: Any) -> None:
    """这条变化的管理群那一份**已经由别处承担**（新建通知），后续副本不再发。"""
    code = _code(status)
    if not project_id or code is None:
        return
    with _lock:
        _last_claimed[project_id] = code
        _last_seen[project_id] = code


def new_order_notified(project_id: str) -> bool:
    return bool(project_id) and project_id in _new_order


def mark_new_order_notified(project_id: str) -> None:
    if project_id:
        _new_order.add(project_id)


def reset() -> None:
    """清空登记（测试用；生产里一个进程只跑一份）。"""
    with _lock:
        _last_claimed.clear()
        _last_seen.clear()
        _new_order.clear()
