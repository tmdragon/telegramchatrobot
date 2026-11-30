"""Sheets 批量写 helper。

Google Sheets API 的配额是**每个项目每分钟 60 次写请求**
(报错原文:Quota exceeded for quota metric 'Write requests' and limit
'Write requests per minute')。

逐格写会把配额瞬间打爆 —— 一个关联 60 个项目的群,保存一次备注+启用就是
120 次写请求,必然 429,而且 gspread 默认客户端不重试,第一个 429 就把整个
保存打断(半完成状态:前面几十行改了,后面没改)。

这里每个函数把 N 次写压成 1 次请求:
- set_cells   → 一次 values.batchUpdate(多 range)
- delete_rows → 一次 spreadsheets.batchUpdate(多 deleteDimension)
- append_rows → 一次 values.append(多行)
"""
from __future__ import annotations

from typing import Any, Sequence

from gspread.utils import rowcol_to_a1


def set_cells(ws: Any, cells: Sequence[tuple[int, int, Any]]) -> int:
    """一次请求写多个单元格，返回写入的格子数。

    cells: [(row, col, value), ...]，row/col 都是 1-indexed。
    """
    if not cells:
        return 0
    data = [
        {"range": rowcol_to_a1(row, col), "values": [[value]]}
        for row, col, value in cells
    ]
    ws.batch_update(data)
    return len(cells)


def delete_rows(ws: Any, row_indices: Sequence[int]) -> int:
    """一次请求删多行（行号 1-indexed），返回删除的行数。

    必须倒序：删下面的行不会影响上面行的行号，删上面的行会让下面行的行号
    错位。倒序在"顺序应用"和"同时应用"两种语义下都指向同一批行。

    注：gspread 自己的 delete_rows 会顺手把本地记账的 rowCount 减掉,这里没做
    —— 本项目不用 resize(),那个计数只影响它,不影响追加(values.append 不看它)。
    """
    if not row_indices:
        return 0
    requests = [
        {
            "deleteDimension": {
                "range": {
                    "sheetId": ws.id,
                    "dimension": "ROWS",
                    "startIndex": idx - 1,
                    "endIndex": idx,
                }
            }
        }
        for idx in sorted(row_indices, reverse=True)
    ]
    ws.client.batch_update(ws.spreadsheet_id, {"requests": requests})
    return len(row_indices)


def append_rows(
    ws: Any,
    rows: Sequence[Sequence[Any]],
    value_input_option: str = "USER_ENTERED",
) -> int:
    """一次请求追加多行，返回追加的行数。"""
    if not rows:
        return 0
    ws.append_rows([list(r) for r in rows], value_input_option=value_input_option)
    return len(rows)
