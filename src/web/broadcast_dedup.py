"""进程内「已成功播报」登记 —— 只给 refresher 的 first_refresh 去重用。

背景（2026-12-10 TTR-6546 / TTR-0677 双播事故）：

- 服务 16:08:37 重启（映射缓存改造），refresher 还没跑过任何一次 refresh
  （``main.py`` 启动只做 ``fetch_all`` + ``cache.replace``，不调 ``refresh_now``，
  所以 ``_initialized`` 一直是 False）。
- 16:10 / 16:12 有人从网页新建两个项目 → ``POST /api/projects`` 走「新建项目即播报」
  已经各播了一次（``note_status_change`` + ``broadcast_pending_changes``）。
- 16:13:45 定时 refresh 第一次跑，``is_first_refresh=True``：它**只看库里持久化的
  ``project_state``** 当旧状态（2026-12-09 刚修过的行为，不能动），而新建项目路径
  不写 ``project_state`` → 库里没有这两行 → 判成「变化」→ 又播了一遍。

这里只做加法：登记本进程内**成功播报过**的状态，以及**最后一次观察到的状态**。
first_refresh 命中「最后一次成功播报 == 当前状态，且播报之后没观察到过别的状态」
就跳过这一条，不进待播队列。

为什么不是简单地按 (project_id, status_code) 记一个集合：A→B→A 这种来回变化必须照播。
判据里带了「播报之后是否又观察到过别的状态」——只要中间观察到过 B（refresh /
内联编辑 / 新建都会记 observe），回到 A 就不算重复，照播。

已知的窄窗口：进程启动到第一次 refresh 之间（默认 5 分钟），如果表格里的状态
A→B→A 翻了两次且中间没有任何观察，这条回退会被当成重复跳过。normal refresh 走
``_previous`` diff，不受影响。
"""
from __future__ import annotations

import threading
from typing import Any, Optional

_lock = threading.Lock()
# project_id -> 最后一次**成功播报**的状态码（已 normalize 成 StatusCode.value）
_last_sent: dict[str, str] = {}
# project_id -> 最后一次**观察到**的状态码（refresh / note_status_change / 播报都会写）
_last_observed: dict[str, str] = {}


def _code(value: Any) -> Optional[str]:
    """把任意状态表示（StatusCode / 枚举值 / 表格原文）统一成 StatusCode.value。

    识别不出来返回 None —— 状态识别不出来的变化本来就不播报。
    """
    if value is None:
        return None
    raw = getattr(value, "value", value)      # StatusCode → "ORDERED"
    if not isinstance(raw, str):
        return None
    from src.models.status import normalize   # 延迟导入：避免模块级循环依赖

    code = normalize(raw)
    return code.value if code is not None else None


def record_observed(project_id: str, status: Any) -> None:
    """记下本进程观察到该项目的状态（不表示播报过）。"""
    code = _code(status)
    if not project_id or code is None:
        return
    with _lock:
        _last_observed[project_id] = code


def record_sent(project_id: str, status: Any) -> None:
    """记下本进程**成功播报**过该项目的这个状态。"""
    code = _code(status)
    if not project_id or code is None:
        return
    with _lock:
        _last_sent[project_id] = code
        _last_observed[project_id] = code


def already_sent(project_id: str, status: Any) -> bool:
    """这条变化本进程是否已经成功播报过（且之后没观察到过别的状态）。

    True = first_refresh 应该跳过它；False = 照常当变化处理。
    """
    code = _code(status)
    if not project_id or code is None:
        return False
    with _lock:
        if _last_sent.get(project_id) != code:
            return False
        return _last_observed.get(project_id) == code


def reset() -> None:
    """清空登记（测试用；生产里一个进程只跑一份，不需要）。"""
    with _lock:
        _last_sent.clear()
        _last_observed.clear()
