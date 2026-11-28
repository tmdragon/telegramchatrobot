"""改号的「表操作」部分：唯一性检查 → 扫描目标 → 写表 → 回滚。

和 src/web/rename.py 分开是因为职责不同：
- 这里只管"对表做什么"（读表、定位、写、回滚）
- src/web/rename.py 管"整体编排"（校验、内存态同步、提示）

写表没有事务，所以任何一格写失败都要把已写的格改回去。
"""
from __future__ import annotations

from typing import Any

from src.web.rename_types import RenameConflict, RenameTarget

# 对账表 schema 固定：B 列 = 项目编号（见 SheetRepo.append_reconciliation）
RECONCILIATION_ID_COLUMN = 2


def assert_unique(new_id: str, *, cfg, sheet_repo, mapping_repo, cache) -> None:
    """新编号不能被任何地方占用 —— 否则两个项目会被 fetch_all 合并成一个。"""
    if cache is not None and cache.get(new_id) is not None:
        raise RenameConflict(f"编号 '{new_id}' 已被占用")
    for ss in cfg.spreadsheets:
        if ss.role == "reconciliation":
            hits = sheet_repo.find_reconciliation_rows(ss.id, ss.name, new_id)
        else:
            hits = sheet_repo.find_project_id_cells(ss.id, ss.name, new_id)
        if hits:
            raise RenameConflict(f"编号 '{new_id}' 已被占用")
    if mapping_repo.find_rows_by_project_id(new_id):
        raise RenameConflict(f"编号 '{new_id}' 已被占用")


def scan_targets(old_id: str, *, cfg, sheet_repo, mapping_repo) -> list[RenameTarget]:
    """找出所有编号等于 old_id 的单元格。"""
    targets: list[RenameTarget] = []
    for ss in cfg.spreadsheets:
        if ss.role == "reconciliation":
            for row in sheet_repo.find_reconciliation_rows(ss.id, ss.name, old_id):
                targets.append(RenameTarget(
                    kind="reconciliation", spreadsheet_id=ss.id,
                    sheet_name=ss.name, row=row, col=RECONCILIATION_ID_COLUMN,
                ))
        else:
            for row, col in sheet_repo.find_project_id_cells(ss.id, ss.name, old_id):
                targets.append(RenameTarget(
                    kind="sheet", spreadsheet_id=ss.id,
                    sheet_name=ss.name, row=row, col=col,
                ))
    for row in mapping_repo.find_rows_by_project_id(old_id):
        targets.append(RenameTarget(
            kind="mapping", spreadsheet_id="",
            sheet_name=mapping_repo.spreadsheet_name, row=row, col=1,
        ))
    return targets


def write_target(t: RenameTarget, old_id: str, new_id: str, *,
                 sheet_repo, mapping_repo) -> None:
    """写入一个目标。

    映射表整表改名（一次调用）：它是"一行一个项目"的表，逐格写反而容易漏。
    写到一半失败时由 rollback 统一撤销。
    """
    if t.kind == "mapping":
        mapping_repo.rename_project_id(old_id, new_id)
    else:
        # update_cell 自带写后重读校验
        sheet_repo.update_cell(t.spreadsheet_id, t.sheet_name,
                               t.row, t.col, new_id)


def rollback(written: list[RenameTarget], old_id: str, new_id: str, *,
             sheet_repo, mapping_repo) -> None:
    """把已写的格改回旧编号。

    映射表用反向改名（new → old）：新编号已确认为全局唯一，
    所以反向改名正好只影响刚改过的那几行 —— 也覆盖"写到一半失败"的情况。
    """
    for t in reversed(written):
        if t.kind == "mapping":
            continue
        try:
            sheet_repo.update_cell(t.spreadsheet_id, t.sheet_name,
                                   t.row, t.col, old_id)
        except Exception:  # noqa: BLE001
            pass  # 回滚失败：原始异常更重要，错误信息里会带出"已回滚"的提示
    try:
        mapping_repo.rename_project_id(new_id, old_id)
    except Exception:  # noqa: BLE001
        pass


def verify_mapping(mapping_repo, old_id: str, new_id: str) -> None:
    """写完映射表后回读校验：旧编号应该没了，新编号应该在。"""
    if mapping_repo.find_rows_by_project_id(old_id):
        raise RuntimeError(f"映射表里仍残留旧编号 {old_id}")
    if not mapping_repo.find_rows_by_project_id(new_id):
        raise RuntimeError(f"映射表里找不到新编号 {new_id}")


def target_dict(t: RenameTarget) -> dict[str, Any]:
    return {
        "kind": t.kind,
        "spreadsheet_id": t.spreadsheet_id,
        "sheet_name": t.sheet_name,
        "row": t.row,
        "col": t.col,
    }
