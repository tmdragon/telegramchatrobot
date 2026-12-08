"""客户来源 —— **只做展示提示，不拦任何绑定**。

口径（用户 2026-12-09 拍板）：

- 客户来源 = 项目编号**第一个 ``-`` 之前**的部分，忽略大小写：
  ``MD-0853`` → ``MD``；``DUND-0002(0001B)-H`` → ``DUND``。
- 编号里没有 ``-`` 的算「无前缀」，同样计数。
- **同一台机器上、同一来源的已绑定项目数**：≤2 绿、3~5 黄、>5 红。
- 纯展示：不拦绑定、不需要确认、不自动解绑，也不参与占用判定（占用判定只在
  :mod:`src.web.vps_occupancy` 里做）。

阈值只在这里定义一次，页面与接口都从这里取，别在模板/JS 里各写一套。
"""
from __future__ import annotations

from collections import Counter
from typing import Iterable

NO_PREFIX = "无前缀"

LEVEL_OK = "ok"
LEVEL_WARN = "warn"
LEVEL_DANGER = "danger"

WARN_AT = 3    # ≥3 → 黄（3~5）
DANGER_AT = 6  # ≥6（即 >5）→ 红

# 颜色之外再给一个词，色弱也能看懂；绿色不加词（本来就是常态）。
LEVEL_TEXT = {LEVEL_OK: "", LEVEL_WARN: "注意", LEVEL_DANGER: "偏多"}

RULE_TEXT = "同一台机器上同一来源的已绑定项目数：≤2 绿、3~5 黄、>5 红；仅提示，不拦绑定"


def source_of(project_id: str | None) -> str:
    """项目编号 → 客户来源（大写；没有 ``-`` 或前缀为空都算「无前缀」）。"""
    text = (project_id or "").strip()
    if "-" not in text:
        return NO_PREFIX
    prefix = text.split("-", 1)[0].strip()
    return prefix.upper() if prefix else NO_PREFIX


def level_of(count: int) -> str:
    """绑定数 → 颜色级别（ok / warn / danger）。"""
    if count >= DANGER_AT:
        return LEVEL_DANGER
    if count >= WARN_AT:
        return LEVEL_WARN
    return LEVEL_OK


def distribution(project_ids: Iterable[str] | None) -> list[dict]:
    """一组项目编号 → 来源分布，按数量从多到少排；第一项是这台机器上最集中的来源。

    每项：``{"source", "count", "level", "level_text", "top"}``。
    重复编号只算一次（同一条绑定不会算两遍）。
    """
    ids = list(dict.fromkeys((pid or "").strip() for pid in (project_ids or [])))
    ids = [pid for pid in ids if pid]
    counts = Counter(source_of(pid) for pid in ids)
    items = [
        {
            "source": source,
            "count": count,
            "level": level_of(count),
            "level_text": LEVEL_TEXT[level_of(count)],
            "top": False,
        }
        for source, count in counts.items()
    ]
    items.sort(key=lambda item: (-item["count"], item["source"]))
    if items:
        items[0]["top"] = True
    return items
