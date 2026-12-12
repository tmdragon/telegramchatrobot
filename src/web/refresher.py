"""BackgroundRefresher：异步包装同步 SheetRepo/MappingRepo 调用。

SheetRepo.fetch_all / MappingRepo.load_all 是 gspread 同步阻塞 IO；
必须通过 asyncio.to_thread 投递到默认 ThreadPoolExecutor 执行，
否则 uvicorn 单线程事件循环会被阻塞。
"""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timezone
from typing import Any, Optional

from src.config import AppConfig
from src.models.project import Mapping
from src.sheets.mapping_repo import MappingRepo
from src.sheets.repo import SheetRepo
from src.store.db import Store
from src.web import broadcast_dedup
from src.web.cache import ProjectCache
from src.web.change_queue import ChangeQueue

log = logging.getLogger(__name__)


class BackgroundRefresher:
    def __init__(
        self,
        sheet_repo: SheetRepo,
        mapping_repo: MappingRepo,
        store: Store,
        cfg: AppConfig,
        cache: ProjectCache,
    ) -> None:
        self.sheet_repo = sheet_repo
        self.mapping_repo = mapping_repo
        self.store = store
        self.cfg = cfg
        self.cache = cache
        # 状态变化检测：上次 refresh 后的 project 快照
        self._previous: dict[str, Project] = {}
        self._initialized = False
        # 待播报的状态变化队列（见 web/change_queue.py 的说明）
        self.pending_changes = ChangeQueue()
        # 商店监测：每个项目的 next_check_at（用于 UI 显示 / 决定是否到时间再查）
        self.store_check_schedule: dict[str, datetime] = {}
        self.online_check_schedule: dict[str, datetime] = {}

    async def backfill_published_at(self) -> int:
        """从 status_history 表回填 Project.published_at(老项目字段未持久化时用)。

        遍历 cache 中所有 PUBLISHED 项目,如果 published_at 为 None,查 store 的
        status_history 表拿最近一次变成 PUBLISHED 的时间,设到 p.published_at。

        Returns:回填成功的项目数。
        """
        if self.cache is None or self.store is None:
            return 0
        from src.models.status import StatusCode
        n = 0
        for p in self.cache.list_projects():
            if p.status is None or p.status.value != "PUBLISHED":
                continue
            if p.published_at is not None:
                continue
            ts = await asyncio.to_thread(
                self.store.get_latest_status_at, p.project_id, "PUBLISHED"
            )
            if ts is not None:
                p.published_at = ts
                n += 1
        return n

    def set_error_count(self, n: int) -> None:
        self._error_count = n

    def note_status_change(self, project: Project) -> None:
        """外部改了项目状态（如 Web 端内联编辑）时调用。

        同步 _previous（否则下次 refresh 会把这次变化又检测出来，播两遍），
        并进待播队列（保证一定会播出去，失败会留下轮重试）。
        """
        self._previous[project.project_id] = project
        self.pending_changes.add(project)
        # 记下观察到的状态：first_refresh 的去重靠它区分「重复」与「A→B→A 真回退」
        broadcast_dedup.record_observed(project.project_id, project.status)

    def sync_status_silently(self, project: Project) -> None:
        """外部改了状态**并且已经另行通知**（如群指令回执）时调用。

        只同步快照与待播队列，**不进队列、不播报**：否则下一次 refresh 的 diff
        会把这次变化再当一次变更播一遍，同一个群里就会出现「回执 + 播报」两条。
        """
        self._previous[project.project_id] = project
        # 队列里如果压着同一条变化（同一状态），摘掉；别的状态的变化不动
        self.pending_changes.ack(project.project_id, status=project.status)
        broadcast_dedup.record_observed(project.project_id, project.status)

    def rename_key(self, old_id: str, new_id: str) -> None:
        """把内存态里所有以 old_id 为键的地方换成 new_id。

        必须同步 _previous：不同步的话下次 refresh 会把新编号当成「新出现的
        项目」→ 视为状态变化 → 多播报一次。
        """
        p = self._previous.pop(old_id, None)
        if p is not None:
            p.rename_to(new_id)
            self._previous[new_id] = p
        if old_id in self.store_check_schedule:
            self.store_check_schedule[new_id] = self.store_check_schedule.pop(old_id)
        if old_id in self.online_check_schedule:
            self.online_check_schedule[new_id] = self.online_check_schedule.pop(old_id)
        self.pending_changes.rename_key(old_id, new_id)

    def _find_project_row(self, project_id: str) -> Optional[int]:
        """查找 project_id 在第一个配置的 sheet 中的行号（1-indexed）。"""
        if not self.cfg.spreadsheets:
            return None
        ss = self.cfg.spreadsheets[0]
        return self.sheet_repo.find_row_by_project_id(
            spreadsheet_id=ss.id,
            worksheet_name=ss.name,
            project_id=project_id,
        )

    def _hydrate_status_changed_at(self, projects: list[Project]) -> None:
        """已迁移到 Store.hydrate_project_state。这里保留空方法以兼容旧调用方。

        推荐直接调 store.hydrate_project_state(projects)。
        """
        self.store.hydrate_project_state(projects)

    async def refresh_now(
        self, spreadsheet_names: Optional[list[str]] = None
    ) -> dict[str, Any]:
        """拉取 sheet + 映射，更新 cache + 持久化到 SQLite。

        Returns:
            {
              "refreshed_at": ISO8601 str,
              "project_count": int,
              "per_spreadsheet": [
                {"spreadsheet_name": str, "ok": bool, "error": str|None, "fetched_rows": int}
              ]
            }
        """
        # 决定要拉哪些 spreadsheet
        targets = [
            ss for ss in self.cfg.spreadsheets
            if spreadsheet_names is None or ss.name in spreadsheet_names
        ]

        per_ss: list[dict[str, Any]] = []
        # 提前初始化 catch-block 也会用到的变量（避免 UnboundLocalError）
        project_count = 0
        is_first_refresh = not self._initialized
        changes: list[Project] = []

        # 软删除标记以库为准：每轮刷新都重新同步一次，标记不会被表格数据冲掉。
        deleted_ids: set[str] = set()
        try:
            deleted_ids = self.store.list_deleted_project_ids()
        except Exception:  # noqa: BLE001 —— 标记读不到就当没有，不能让刷新整体失败
            log.warning("refresh: 读取已删除项目标记失败，本轮按未删除处理")
        self.cache.set_deleted(deleted_ids)

        # fetch_all 是同步阻塞 —— 必须 to_thread
        try:
            projects = await asyncio.to_thread(self.sheet_repo.fetch_all, targets)
            # 2026-12-09 线上事故：重启后第一次 refresh 原本**不计算变化**，重启期间
            # 发生的状态变化/新项目会被永久吞掉（AAW-0385/0386 就是这么丢的）。
            # 所以先在 hydrate 之前把库里持久化的状态抓下来当"旧状态"。
            prev_states = {
                p.project_id: self.store.get_project_state(p.project_id) for p in projects
            }
            # SheetRepo 默认 status_changed_at = fetched_at（每次 rebuild dict 都重写）。
            # 用持久化的 project_state 表覆盖，让 status_changed_at 跨重启持续。
            self._hydrate_status_changed_at(projects)
            project_count = len(projects)

            # 计算状态变化（在替换 cache 与 _previous 之前）
            new_index = {p.project_id: p for p in projects}
            if is_first_refresh:
                # 第一次刷新：用库里的状态码当旧状态；库里没有记录 → 当新项目。
                # 例外：**冷启动**（库里一条状态都没有）时仍然不算变化，
                # 否则全新部署会把全部项目当成"新项目"播一遍。
                known = [state for state in prev_states.values() if state is not None]
                if known:
                    for pid, new_p in new_index.items():
                        new_code = new_p.status.value if new_p.status else None
                        if new_code is None:
                            # 状态识别不出来（例如表格里写了「测试」）→ 没法播报，跳过
                            continue
                        prev = prev_states.get(pid)
                        if prev is None or prev[0] != new_code:
                            changes.append(new_p)
            else:
                for pid, new_p in new_index.items():
                    old_p = self._previous.get(pid)
                    if old_p is None:
                        # 新出现的项目 → 视为变化
                        changes.append(new_p)
                    elif old_p.status != new_p.status:
                        # 仅 status 码变化才算变化（status_changed_at 在每次
                        # SheetRepo 重建 dict 时都会被重写为 fetched_at，不能
                        # 拿来当 diff 信号）
                        changes.append(new_p)
            if is_first_refresh:
                # 2026-12-10（TTR-6546 / TTR-0677 双播）：**只加一层去重**，
                # 不动上面「用库里 project_state 当旧状态」的判据 —— 2026-12-09 刚修过
                # 它吞变化的问题（AAW-0385 / AAW-0386 因此丢过播报）。
                # 本进程内已经成功播报过这条变化（且之后没观察到过别的状态）就跳过：
                # 典型场景就是重启后、第一次 refresh 之前新建的项目 —— 它走
                # 「新建项目即播报」已经播过一次，库里又没有 project_state 行。
                changes = [
                    p for p in changes
                    if not broadcast_dedup.already_sent(p.project_id, p.status)
                ]
            # 已删除的项目不算状态变化：不进待播队列、不播报（删除/恢复本身也不发消息）。
            if deleted_ids:
                changes = [p for p in changes if p.project_id not in deleted_ids]
            if changes:
                log.info(
                    "refresh: 检测到 %d 个状态变化（first_refresh=%s）：%s",
                    len(changes), is_first_refresh,
                    "、".join(p.project_id for p in changes[:20]),
                )
            # 记下本次观察到的状态。**必须放在上面的去重判定之后**：
            # 先记的话，本次观察会把「播报之后又观察到过别的状态」这条线索冲掉，
            # A→B→A 的真回退就会被误判成重复而漏播。
            for p in projects:
                broadcast_dedup.record_observed(p.project_id, p.status)
            # 变化进待播队列：_previous 会被这次 refresh 消费掉，
            # 光靠「跟上次比」找不回来，必须先存下来。
            for p in changes:
                self.pending_changes.add(p)
            # 提交新快照
            self._previous = new_index
            self._initialized = True
            self.cache.replace(projects)
            # 回填 published_at(老项目 published_at 是 None,从 status_history 表查)
            await self.backfill_published_at()
            # 持久化
            now = datetime.now(timezone.utc)
            for ss in targets:
                try:
                    sh = await asyncio.to_thread(self.sheet_repo.client.open_by_key, ss.id)
                    ws = await asyncio.to_thread(sh.worksheet, ss.name)
                    rows = await asyncio.to_thread(ws.get_all_values)
                    await asyncio.to_thread(
                        self.store.save_sheet_snapshot,
                        ss.id, ss.name, now, json.dumps(rows, ensure_ascii=False), None,
                    )
                    per_ss.append({
                        "spreadsheet_name": ss.name,
                        "ok": True, "error": None, "fetched_rows": len(rows),
                    })
                except Exception as e:  # noqa: BLE001
                    per_ss.append({
                        "spreadsheet_name": ss.name,
                        "ok": False, "error": f"{type(e).__name__}: {e}", "fetched_rows": 0,
                    })
        except Exception as e:  # noqa: BLE001
            # fetch_all 整体失败：所有 target 标 ok=false
            project_count = 0
            for ss in targets:
                per_ss.append({
                    "spreadsheet_name": ss.name,
                    "ok": False, "error": f"{type(e).__name__}: {e}", "fetched_rows": 0,
                })
            self.cache.set_error_count(len(targets))

        # 映射（最佳努力，失败不计入 error_count）
        try:
            mappings = await asyncio.to_thread(self.mapping_repo.load_all)
            for m in mappings:
                await asyncio.to_thread(self.store.save_mapping_snapshot, m)
        except Exception:  # noqa: BLE001
            pass

        return {
            "refreshed_at": datetime.now(timezone.utc).isoformat(),
            "project_count": project_count,
            "per_spreadsheet": per_ss,
            "changes": changes,
            "is_first_refresh": is_first_refresh,
        }