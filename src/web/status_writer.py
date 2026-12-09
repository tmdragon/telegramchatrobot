"""把项目状态写回 Google Sheets（自动化用）。

谁在用：

- 通知接口（``POST /api/v1/notify/project``）：消息发到客户群之后，把状态写成「对方验收中」。
- 提审 worker：开始提审（领取任务）时把状态写成「复审中」。

写入路径跟后台内联编辑（``PUT /api/projects/{id}/fields/{field_id}``）一致：
定位状态单元格 → ``SheetRepo.update_cell``（写后重读校验）→ 同步 cache → 记 status_history。

两个刻意的取舍：

- **只播一次、只播客户群**：状态写成功后往该项目的客户群发一条简短的状态变更
  播报（``src/web/status_broadcast.py``）。两处状态改动（通知接口写「对方验收中」、
  worker 写「复审中」）都走本模块这一个入口，所以不会各播一遍。
  - **写失败不播报**：状态没写成功就没有"状态变更"可播,只记日志 + 告警管理员群。
  - **播报失败不影响状态写入**：状态已经写成功了,播报失败只记日志 + 告警管理员群。
  - 不调 ``refresher.note_status_change``、也不进待播队列:状态是通过就地改 cache 里的
    Project 对象同步的，refresher 的 ``_previous`` 持有的是同一个对象，所以下一次 refresh
    不会把这次变化再当成"新变化"播出去（否则客户群会收到两条）。
- **失败不抛**：一律返回 :class:`StatusWriteResult`。写状态是附加动作，不能让通知发不出去、
  也不能让提审任务失败——调用方负责记日志 + 告警管理员群。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from src.models.status import StatusCode
from src.models.status import normalize as normalize_status

log = logging.getLogger(__name__)

# 状态列的取值以 Google Sheets 的状态下拉为准（与 src/web/filters.py:STATUS_DISPLAY 的
# 显示名一致）。写入必须用下拉里的原文，否则表的数据验证会把它判成非法值。
STATUS_CLIENT_REVIEW = "对方验收中"
STATUS_SECOND_REVIEW = "复审中"
# 群指令「测试通过」的两段状态：先等 AAB 包，打出来后再等提审（合并时新增，播报逻辑不变）。
STATUS_WAITING_AAB = "等待AAB包"
STATUS_WAITING_SUBMIT = "等待提审"


@dataclass
class StatusWriteResult:
    ok: bool
    written: bool = False  # 真的写了 sheet
    skipped: bool = False  # 已经是目标状态，没写（省一次写配额）
    value: str = ""
    error: Optional[str] = None


def _current_code(project) -> Optional[StatusCode]:
    if project.status is not None:
        return project.status
    return normalize_status(project.status_raw)


def _locate_status_cell(project, cfg) -> Optional[tuple[str, str, int, int]]:
    """找出要写的状态单元格 (spreadsheet_id, sheet_name, row, col)。

    一个项目可能跨多张表；优先写第一个配置的（master）表——跟商店监测写「已上架」
    用的是同一张表。找不到就退到第一个带状态列的表。
    """
    cells = [
        (sheet.spreadsheet_id, sheet.sheet_name, field.row_index, field.column_index)
        for sheet in project.sheets
        for field in sheet.fields
        if field.recognized_as == "status"
    ]
    if not cells:
        return None
    spreadsheets = getattr(cfg, "spreadsheets", None) or []
    master_id = getattr(spreadsheets[0], "id", None) if spreadsheets else None
    if master_id:
        for cell in cells:
            if cell[0] == master_id:
                return cell
    return cells[0]


async def set_project_status(app, project_id: str, *, value: str, actor: str) -> StatusWriteResult:
    """把项目状态写成 ``value``。**任何失败都只体现在返回值里，不抛。**"""
    try:
        return await _set_project_status(app, project_id, value=value, actor=actor)
    except Exception as exc:  # noqa: BLE001 —— 写状态失败不能连累调用方
        log.exception("status write crashed (project=%s actor=%s)", project_id, actor)
        return StatusWriteResult(
            ok=False, value=value, error=f"{type(exc).__name__}: {exc}"[:200]
        )


async def _set_project_status(app, project_id: str, *, value: str, actor: str) -> StatusWriteResult:
    cache = getattr(app.state, "cache", None)
    project = cache.get(project_id) if cache is not None else None
    if project is None:
        return StatusWriteResult(ok=False, value=value, error="项目不在当前快照里")

    target = normalize_status(value)
    if target is None:
        return StatusWriteResult(ok=False, value=value, error=f"目标状态 {value!r} 不在状态表里")
    if _current_code(project) == target:
        # 已经是目标状态：不写，省一次 Sheets 写配额。
        return StatusWriteResult(ok=True, skipped=True, value=value)

    sheet_repo = getattr(app.state, "sheet_repo", None)
    if sheet_repo is None:
        return StatusWriteResult(ok=False, value=value, error="sheet_repo 没配置")
    cell = _locate_status_cell(project, getattr(app.state, "cfg", None))
    if cell is None:
        return StatusWriteResult(ok=False, value=value, error="项目表里没有状态列")

    spreadsheet_id, sheet_name, row, col = cell
    # gspread 是同步阻塞 IO，必须丢到线程池，否则会卡住事件循环。
    verified = await asyncio.to_thread(
        sheet_repo.update_cell, spreadsheet_id, sheet_name, row, col, value
    )
    cache.update_field_value(project_id, spreadsheet_id, sheet_name, row, col, verified)

    now = datetime.now(timezone.utc)
    code = normalize_status(verified) or target
    store = getattr(app.state, "store", None)
    if store is not None:
        await asyncio.to_thread(store.record_status, project_id, code.value, now)
    project.status = code
    project.status_raw = verified
    project.status_changed_at = now
    if code.value == "PUBLISHED":
        project.published_at = now
    log.info("status written: project=%s value=%s actor=%s", project_id, verified, actor)
    # 状态写成功 → 往该项目的客户群播报一次状态变更（用户 2026-12-08 要求）。
    # 两处状态改动（通知接口 / worker）都经过这里，所以只播一次。
    # 播报失败不影响状态写入：状态已经写成功了。
    await _broadcast_status_change(
        app, project_id=project_id, project=project, new_status=verified, actor=actor
    )
    return StatusWriteResult(ok=True, written=True, value=verified)


async def _broadcast_status_change(app, *, project_id, project, new_status, actor) -> None:
    """状态写成功后的客户群播报。**任何失败都吞掉**（不能连累状态写入）。"""
    try:
        from src.web.status_broadcast import broadcast_status_change

        await broadcast_status_change(
            app,
            project_id=project_id,
            project_name=getattr(project, "project_name", None),
            new_status=new_status,
            actor=actor,
        )
    except Exception:  # noqa: BLE001
        log.exception("status broadcast crashed (project=%s actor=%s)", project_id, actor)
