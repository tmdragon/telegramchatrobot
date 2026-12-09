"""状态变化待播队列。

`BackgroundRefresher.refresh_now()` 检测到状态变化后会"消费"掉它（更新
`_previous` 快照），但变化要等真正播报出去才算结束。这里用一个独立的队列
把两者分开：

- 检测到变化 → 入队
- 播报成功 → 出队
- 播报失败 → 留在队列里，下一轮重试

为什么不能只靠"跟上次刷新比"：refresh_now() 有多个调用方（定时刷新 /
手动刷新 / 商店上架监测 / 在架监控 / 手动「立即监测」按钮）。任何一个抢先
refresh 都会把变化消费掉，光靠 diff 再也找不回来 —— 客户群永远收不到那次
播报。这正是"有时候改完状态群里没动静"的第二个原因。

2026-12-09 线上事故之后补的三件事：

- **同一个项目的多次变化都保留**（按发生顺序）：以前是 dict 覆盖，一轮里
  ORDERED → MAKING → CLIENT_REVIEW 只会播最后一条，中间那条丢了。
  只有「紧接着重复入队同状态」才去重（那是同一件事被检测了两遍）。
- **失败次数**：`requeue` 会累加，`attempts()` 给调用方判断「还要不要继续重试」。
- `ack(project_id, status=...)` 可以只摘掉某一条变化（一个项目可能同时压着两条）。
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.models.project import Project

log = logging.getLogger(__name__)


def _same_status(a: "Project", b: "Project") -> bool:
    return getattr(a, "status", None) == getattr(b, "status", None)


class ChangeQueue:
    """project_id → [变化…] 的待播队列（同一项目的多次变化按顺序都保留）。"""

    def __init__(self) -> None:
        self._items: dict[str, list[Project]] = {}
        self._attempts: dict[str, int] = {}

    # ---------- 入队 / 取走 ----------

    def add(self, project: "Project") -> None:
        """入队。同项目紧邻的同状态重复入队只留最新那条；状态不同则追加。"""
        bucket = self._items.setdefault(project.project_id, [])
        if bucket and _same_status(bucket[-1], project):
            bucket[-1] = project          # 同一件事被检测了两遍 → 覆盖
        else:
            bucket.append(project)
        self._attempts.pop(project.project_id, None)   # 新变化重新计数

    def peek(self) -> list["Project"]:
        """查看待播变化（不移除）。"""
        return [p for bucket in self._items.values() for p in bucket]

    def take(self) -> list["Project"]:
        """原子取走全部待播变化。

        取走而不是读取：两个调用方（定时刷新 / 手动刷新）同时跑时，
        同一个变化不会被播两遍。失败次数**不清零**（下一轮还要接着算）。
        """
        out = self.peek()
        self._items.clear()
        return out

    # ---------- 出队 / 放回 ----------

    def ack(self, project_id: str, status: object | None = None) -> None:
        """标记已播报成功，出队。

        ``status`` 给了就只摘掉状态相同的那一条（一个项目可能同时压着多条变化）；
        不给就摘掉这个项目的全部。
        """
        bucket = self._items.get(project_id)
        if bucket is None:
            return
        if status is None:
            self._items.pop(project_id, None)
        else:
            kept = [p for p in bucket if getattr(p, "status", None) != status]
            if kept:
                self._items[project_id] = kept
            else:
                self._items.pop(project_id, None)
        if project_id not in self._items:
            self._attempts.pop(project_id, None)

    def requeue(self, project: "Project") -> int:
        """发送失败 → 放回队列，下一轮重试。返回累计失败次数。"""
        bucket = self._items.setdefault(project.project_id, [])
        if bucket and _same_status(bucket[-1], project):
            bucket[-1] = project
        else:
            bucket.append(project)
        count = self._attempts.get(project.project_id, 0) + 1
        self._attempts[project.project_id] = count
        return count

    def attempts(self, project_id: str) -> int:
        """这个项目的变化已经连续失败/重试了几次。"""
        return self._attempts.get(project_id, 0)

    # ---------- 改编号 ----------

    def rename_key(self, old_id: str, new_id: str) -> bool:
        """把队列里 old_id 的条目挪到 new_id（同时改 Project.project_id）。

        队列的 key 就是 project_id：不同步的话会把一个已经不存在的旧编号
        播给客户群。返回是否真的挪动了。
        """
        bucket = self._items.pop(old_id, None)
        if bucket is None:
            return False
        for item in bucket:
            item.rename_to(new_id)
        self._items[new_id] = bucket
        attempts = self._attempts.pop(old_id, None)
        if attempts is not None:
            self._attempts[new_id] = attempts
        return True

    def __len__(self) -> int:
        return sum(len(bucket) for bucket in self._items.values())
