"""改号功能共享的数据类型与异常。

单独一个模块是为了避免 src/web/rename.py 和 src/web/rename_plan.py 互相 import
（编排层要用计划层的函数，计划层要用编排层的异常类型）。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class RenameError(Exception):
    """改号失败。status_code 供路由层映射成 HTTP 状态码。"""

    status_code = 400


class RenameConflict(RenameError):
    """新编号已被别的项目占用。"""

    status_code = 409


class RenameWriteError(RenameError):
    """写表失败（已尝试回滚）。"""

    status_code = 502


@dataclass
class RenameTarget:
    """一个要改编号的单元格。"""

    kind: str            # "sheet" | "reconciliation" | "mapping"
    spreadsheet_id: str  # mapping 类型为空（映射表按名字打开）
    sheet_name: str
    row: int
    col: int


@dataclass
class RenameResult:
    old_project_id: str
    new_project_id: str
    updated: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
