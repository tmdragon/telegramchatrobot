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
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from src.models.project import Project


class ChangeQueue:
    """project_id → Project 的待播变化队列（同一个项目只留最新一次）。"""

    def __init__(self) -> None:
        self._items: dict[str, Project] = {}

    def add(self, project: "Project") -> None:
        """入队（覆盖同项目的旧记录）。"""
        self._items[project.project_id] = project

    def peek(self) -> list["Project"]:
        """查看待播变化（不移除）。"""
        return list(self._items.values())

    def take(self) -> list["Project"]:
        """原子取走全部待播变化。

        取走而不是读取：两个调用方（定时刷新 / 手动刷新）同时跑时，
        同一个变化不会被播两遍。
        """
        out = list(self._items.values())
        self._items.clear()
        return out

    def ack(self, project_id: str) -> None:
        """标记某个变化已播报成功，出队。"""
        self._items.pop(project_id, None)

    def rename_key(self, old_id: str, new_id: str) -> bool:
        """把队列里 old_id 的条目挪到 new_id（同时改 Project.project_id）。

        队列的 key 就是 project_id：不同步的话会把一个已经不存在的旧编号
        播给客户群。返回是否真的挪动了。
        """
        item = self._items.pop(old_id, None)
        if item is None:
            return False
        item.rename_to(new_id)
        self._items[new_id] = item
        return True

    def requeue(self, project: "Project") -> None:
        """发送失败 → 放回队列，下一轮重试。"""
        self._items[project.project_id] = project

    def __len__(self) -> int:
        return len(self._items)
