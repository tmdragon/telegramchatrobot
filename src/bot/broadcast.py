"""BroadcastSvc：全员播报服务。

对每条 enabled 映射：
1. cache.get(project_id) 拿 Project
2. 计算 dwell_seconds、判定是否超阈值
3. skip_if_no_change 且与上次成功播报完全相同 → skip
4. 渲染 Markdown → BotService.send_message
5. 失败 1s/2s/4s 指数退避；最终失败 → mapping.last_error = "❌ 无法发送"
6. 成功 → store.log_broadcast + store.record_status + store.save_mapping_snapshot

dryrun=True 时只渲染首条 enabled 映射的 preview，不发、不写 log。

管理员告警：失败 > 0 时调 notify_admin（懒加载，避免循环 import）。

trigger 语义（footer 文案来源）：
- SCHEDULED：cron / /reload 全员播报
- STATUS_CHANGE：状态变更事件驱动（refresh diff、商店上架监测、滞留提醒）
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Any, Optional

from src.bot.service import BotService
from src.bot.templates import (
    BroadcastTrigger,
    render_broadcast,
    render_dryrun_preview,
)
from src.models.project import Mapping, Project
from src.sheets.mapping_repo import MappingRepo
from src.store.db import Store
from src.web.cache import ProjectCache


class BroadcastSvc:
    def __init__(
        self,
        bot_service: BotService,
        mapping_repo: MappingRepo,
        store: Store,
        cache: ProjectCache,
        admin_chat_id: int,
        *,
        per_status_thresholds: Optional[dict[str, int]] = None,
        admin_broadcast_chats: Optional[list[str]] = None,
        retry_delays: tuple[float, ...] = (1.0, 2.0, 4.0),
    ) -> None:
        self.bot_service = bot_service
        self.mapping_repo = mapping_repo
        self.store = store
        self.cache = cache
        self.admin_chat_id = admin_chat_id
        # 默认 14 天阈值；显式传入则覆盖
        self.per_status_thresholds: dict[str, int] = {
            "MAKING": 14, "CLIENT_REVIEW": 7, "UNPAID": 30,
            **(per_status_thresholds or {}),
        }
        # 内部管理群（与 admin_chat_id 私聊告警不同；这些群收所有项目的播报）
        self.admin_broadcast_chats: list[str] = list(admin_broadcast_chats or [])
        self.retry_delays = retry_delays

    def _exceeded_threshold(self, project) -> bool:
        if project.status is None or project.status_changed_at is None:
            return False
        dwell_days = (datetime.now(timezone.utc) - project.status_changed_at).days
        threshold = self.per_status_thresholds.get(project.status.value, 14)
        return dwell_days > threshold

    async def _send_with_retry(self, chat_id: str | int, text: str) -> bool:
        """返回 True = 成功，False = 全部重试失败。失败时把最后一个异常存在 self._last_send_error。"""
        last_error: Optional[BaseException] = None
        # 首发 + len(retry_delays) 次重试
        for attempt in range(len(self.retry_delays) + 1):
            try:
                await self.bot_service.send_message(chat_id, text)
                return True
            except Exception as e:  # noqa: BLE001
                last_error = e
                if attempt < len(self.retry_delays):
                    await asyncio.sleep(self.retry_delays[attempt])
        self._last_send_error = last_error
        return False

    async def broadcast_project(
        self,
        project: Project,
        *,
        trigger: BroadcastTrigger = BroadcastTrigger.STATUS_CHANGE,
    ) -> dict:
        """单项目播报（事件驱动）。

        与 broadcast_all 的区别：
        - 不读 cache（直接用传入的 project 对象）
        - 不受 skip_if_no_change 影响（已确认变化才调进来）
        - 失败时也 notify_admin

        Args:
            project: 要播报的项目对象（直接传入，不从 cache 读）
            trigger: footer 文案来源——默认 STATUS_CHANGE，因为本函数通常在
                     状态变更被检测到后调用；少数情况下可显式传 SCHEDULED。

        Returns:
            {sent, skipped, failed}
        """
        self._last_send_error = None

        try:
            mappings: list[Mapping] = await asyncio.to_thread(self.mapping_repo.load_all)
        except Exception:  # noqa: BLE001
            mappings = []

        enabled_mappings = {m.project_id: m for m in mappings if m.enabled}
        proj_mapping = enabled_mappings.get(project.project_id)

        targets: list[tuple[str, Optional[Mapping]]] = []
        if proj_mapping is not None:
            targets.append((proj_mapping.chat_id, proj_mapping))
        for ac in self.admin_broadcast_chats:
            if not any(chat_id == ac for chat_id, _ in targets):
                targets.append((ac, None))

        if not targets:
            return {"sent": 0, "skipped": 0, "failed": 0}

        sent = 0
        failed = 0
        now = datetime.now(timezone.utc)
        exceeded = self._exceeded_threshold(project)

        for chat_id, target_mapping in targets:
            if target_mapping is None:
                target_mapping = proj_mapping or Mapping(
                    project_id=project.project_id,
                    chat_id=chat_id,
                )
            text = render_broadcast(project, target_mapping, now, exceeded, trigger=trigger)
            ok = await self._send_with_retry(chat_id, text)
            sent_at = datetime.now(timezone.utc)
            if ok:
                sent += 1
                self.store.log_broadcast(
                    project_id=project.project_id,
                    chat_id=chat_id,
                    status_code=project.status.value if project.status else "UNKNOWN",
                    message_text=text,
                    sent_at=sent_at,
                    success=True,
                    error=None,
                )
                if project.status and project.status_changed_at:
                    self.store.record_status(
                        project.project_id, project.status.value, project.status_changed_at
                    )
            else:
                failed += 1
                # 失败也要落库 —— 之前只有 success=1 的行，失败完全查不到，
                # 排查"为什么没播报"时连记录都没有。
                self.store.log_broadcast(
                    project_id=project.project_id,
                    chat_id=chat_id,
                    status_code=project.status.value if project.status else "UNKNOWN",
                    message_text=text,
                    sent_at=sent_at,
                    success=False,
                    error=str(self._last_send_error),
                )
                if proj_mapping is not None and chat_id == proj_mapping.chat_id:
                    proj_mapping.last_error = f"❌ 无法发送: {self._last_send_error}"
                    await asyncio.to_thread(self.store.save_mapping_snapshot, proj_mapping)

        if failed > 0:
            from src.bot.notifications import notify_admin
            from src.bot.templates import escape_markdown_v2
            await notify_admin(
                self.bot_service, self.admin_chat_id,
                # 整条转义：project= 和 project_id 里的 - 都是保留字符,
                # 不转义的话这条告警自己也被 Telegram 拒收 —— 播报失败
                # 就变成完全静默。
                escape_markdown_v2(
                    f"⚠ 状态变化播报失败: project={project.project_id} failed={failed}"
                ),
            )

        return {"sent": sent, "skipped": 0, "failed": failed}

    async def broadcast_pending_changes(self, refresher: Any) -> dict:
        """把 refresher 待播队列里的状态变化发出去。

        - 发送成功的 → 出队
        - 发送失败的 → 留在队列里，下一轮重试
        - 没有目标群的 → 出队（没人可播，留着也没用）

        所有 refresh_now() 的调用方都该走这里：refresh_now() 会消费掉状态
        变化，任何一个调用方只播报自己关心的项目，其余项目的变化就被吃掉
        了 —— 客户群永远收不到那次播报。
        """
        sent = 0
        failed = 0
        for project in refresher.pending_changes.take():
            try:
                result = await self.broadcast_project(project)
            except Exception:  # noqa: BLE001
                failed += 1
                refresher.pending_changes.requeue(project)
                continue
            if result.get("sent", 0) > 0:
                sent += 1
            elif result.get("failed", 0) > 0:
                failed += 1
                refresher.pending_changes.requeue(project)
            # sent==0 且 failed==0 → 没有启用映射的目标群，出队不再重试
        return {"sent": sent, "failed": failed}

    async def broadcast_project_now(
        self, refresher: Any, project: Project,
        *, trigger: BroadcastTrigger = BroadcastTrigger.STATUS_CHANGE,
    ) -> dict:
        """立刻播报某个项目，并把它从待播队列里摘掉（失败则放回，下轮重试）。

        监测类任务用这个：既保证这个项目马上播出去，又不会跟
        broadcast_pending_changes 重复播。
        """
        refresher.pending_changes.ack(project.project_id)
        result = await self.broadcast_project(project, trigger=trigger)
        if result.get("failed", 0) > 0:
            refresher.pending_changes.requeue(project)
        return result

    async def broadcast_internal_only(self, project: Project) -> dict:
        """只发到内部管理群（admin_broadcast_chats），不发给项目映射群。

        用途：滞留阈值播报等只提醒管理员/内部群、不打扰客户群的场景。
        """
        return await self.broadcast_internal_only_with_text(
            self._render_internal_text(project), escape=False,
        )

    async def broadcast_internal_only_with_text(
        self, text: str, *, escape: bool = True,
    ) -> dict:
        """发任意文本到所有 admin_broadcast_chats（不重渲染模板）。

        escape=True（默认）：整段按 MarkdownV2 转义后再发。项目编号里的 "-"
        （如 TTR-1001）、统计行里的 "="、感叹号都是保留字符，不转义的话
        Telegram 直接拒收，内部群一条都收不到。
        已经自己转义好的文案（如 _render_internal_text）传 escape=False。
        """
        if escape:
            from src.bot.templates import escape_markdown_v2
            text = escape_markdown_v2(text)
        sent = 0
        failed = 0
        for ac in self.admin_broadcast_chats:
            try:
                ok = await self._send_with_retry(ac, text)
                if ok:
                    sent += 1
                else:
                    failed += 1
            except Exception:  # noqa: BLE001
                failed += 1
        return {"sent": sent, "failed": failed, "skipped": 0}

    def _render_internal_text(self, project: Project) -> str:
        """渲染"滞留提醒"专用文案：包含项目 ID / 状态 / 停留时长。"""
        from src.web.filters import humanize_duration
        from src.bot.templates import escape_code_entity, escape_markdown_v2, status_display_text
        now = datetime.now(timezone.utc)
        dwell_seconds = 0
        if project.status_changed_at:
            dwell_seconds = max(0, int((now - project.status_changed_at).total_seconds()))
        status_text = status_display_text(project) or "未知"
        name = project.project_name or "（未命名）"
        # 项目编号带 - (如 TTR-1001) 就是 MarkdownV2 保留字符,不转义的话
        # 这条内部提醒永远发不出去。
        return (
            f"⏰ *滞留提醒* — {escape_markdown_v2(project.project_id)} "
            f"{escape_markdown_v2(name)}\n"
            f"▸ 状态：`{escape_code_entity(status_text)}`\n"
            f"▸ 停留时长：`{humanize_duration(dwell_seconds)}`（超时未变）"
        )

    async def broadcast_custom_to_all_groups(
        self,
        content: str,
        chat_ids: Optional[list[str]] = None,
    ) -> dict:
        """向启用的客户群发送自定义内容(不走 render_broadcast)。

        用于节日祝福、运营公告等场景:同一条文案发给所有(或指定的)chat_id,
        每个 chat_id 一条,失败的计入 failed 但不阻断其他发送。

        Args:
            content: 要发送的文本（纯文本，会按 MarkdownV2 转义后再发）
            chat_ids: 可选白名单;提供时只发给这些 chat_id 的 enabled mappings

        Returns:
            {sent, failed, total}
        """
        from src.bot.templates import escape_markdown_v2

        # 节日预设祝福语里就有 "!"(保留字符) —— 不转义的话整条祝福语发不出去。
        content = escape_markdown_v2(content)
        self._last_send_error = None
        try:
            mappings: list[Mapping] = await asyncio.to_thread(self.mapping_repo.load_all)
        except Exception:  # noqa: BLE001
            mappings = []
        enabled = [m for m in mappings if m.enabled and m.chat_id]
        if chat_ids:
            target_set = set(chat_ids)
            enabled = [m for m in enabled if m.chat_id in target_set]

        sent = 0
        failed = 0
        for m in enabled:
            try:
                await self.bot_service.send_message(m.chat_id, content)
                sent += 1
            except Exception:  # noqa: BLE001
                failed += 1
        return {"sent": sent, "failed": failed, "total": len(enabled)}

    async def broadcast_all(
        self,
        skip_if_no_change: bool = True,
        dryrun: bool = False,
    ) -> dict:
        """全员播报。

        Returns:
            {sent, skipped, failed, dryrun, preview?}
        """
        self._last_send_error = None

        # mapping_repo.load_all 同步 gspread → to_thread
        try:
            mappings: list[Mapping] = await asyncio.to_thread(self.mapping_repo.load_all)
        except Exception:  # noqa: BLE001
            mappings = []  # 整段失败视为无可播报

        # project_id → enabled mapping 索引
        enabled_mappings = {m.project_id: m for m in mappings if m.enabled}

        sent = 0
        skipped = 0
        failed = 0
        first_preview: Optional[str] = None

        for project in self.cache.list_projects():
            if project.status is None or project.status_changed_at is None:
                continue  # 没状态的项目跳过

            now = datetime.now(timezone.utc)
            exceeded = self._exceeded_threshold(project)

            # 构建该项目的播报目标：(chat_id, 可选 source Mapping)
            proj_mapping = enabled_mappings.get(project.project_id)
            targets: list[tuple[str, Optional[Mapping]]] = []
            if proj_mapping is not None:
                targets.append((proj_mapping.chat_id, proj_mapping))
            for ac in self.admin_broadcast_chats:
                # 去重：如果 admin chat 恰好等于项目自己的 chat，不再重复发送
                if not any(chat_id == ac for chat_id, _ in targets):
                    targets.append((ac, None))

            for chat_id, target_mapping in targets:
                # skip_if_no_change 判定：(project_id, chat_id) 对独立计数
                if skip_if_no_change:
                    last = self.store.latest_successful_broadcast(project.project_id, chat_id)
                    if last is not None:
                        last_code, last_changed_at, _last_text = last
                        curr_changed_at = project.status_changed_at.isoformat()
                        if last_changed_at == curr_changed_at and last_code == project.status.value:
                            skipped += 1
                            continue

                # admin chat 没有自己的 mapping，用项目自身 mapping 或 stub
                if target_mapping is None:
                    target_mapping = proj_mapping or Mapping(
                        project_id=project.project_id,
                        chat_id=chat_id,
                    )

                text = render_broadcast(project, target_mapping, now, exceeded,
                                      trigger=BroadcastTrigger.SCHEDULED)

                if dryrun:
                    if first_preview is None:
                        first_preview = render_dryrun_preview(project, target_mapping, now,
                                                             trigger=BroadcastTrigger.SCHEDULED)
                    continue

                ok = await self._send_with_retry(chat_id, text)
                sent_at = datetime.now(timezone.utc)
                if ok:
                    sent += 1
                    self.store.log_broadcast(
                        project_id=project.project_id,
                        chat_id=chat_id,
                        status_code=project.status.value,
                        message_text=text,
                        sent_at=sent_at,
                        success=True,
                        error=None,
                    )
                    self.store.record_status(
                        project.project_id,
                        project.status.value,
                        project.status_changed_at,
                    )
                else:
                    failed += 1
                    # 失败也落库（跟 broadcast_project 一致）
                    self.store.log_broadcast(
                        project_id=project.project_id,
                        chat_id=chat_id,
                        status_code=project.status.value,
                        message_text=text,
                        sent_at=sent_at,
                        success=False,
                        error=str(self._last_send_error),
                    )
                    # 仅在项目自己的 mapping 上写 last_error（admin chat 无对应 mapping）
                    if proj_mapping is not None and chat_id == proj_mapping.chat_id:
                        proj_mapping.last_error = f"❌ 无法发送: {self._last_send_error}"
                        await asyncio.to_thread(self.store.save_mapping_snapshot, proj_mapping)

        # 失败汇总 → 管理员告警
        if failed > 0 and not dryrun:
            from src.bot.notifications import notify_admin
            from src.bot.templates import escape_markdown_v2

            await notify_admin(
                self.bot_service, self.admin_chat_id,
                escape_markdown_v2(
                    f"⚠ 播报部分失败: sent={sent} skipped={skipped} failed={failed}"
                ),
            )

        result = {
            "sent": sent, "skipped": skipped, "failed": failed,
            "dryrun": dryrun,
        }
        if first_preview is not None:
            result["preview"] = first_preview
        return result
