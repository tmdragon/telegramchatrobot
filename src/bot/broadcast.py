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
import logging
import time
from datetime import datetime, timezone
from typing import Any, Optional

from src.bot import admin_copy
from src.bot.admin_status_copy import send_admin_copies
from src.bot.service import BotService
from src.bot.templates import (
    BroadcastTrigger,
    render_broadcast,
    render_dryrun_preview,
)
from src.models.project import Mapping, Project
from src.sheets.mapping_repo import MappingRepo
from src.store.db import Store
from src.web import broadcast_dedup
from src.web.cache import ProjectCache

log = logging.getLogger(__name__)

# 同一个群连续两条之间的最小间隔（秒）：Telegram 对同群有速率限制，
# 多个项目同时播到同一个群时，太快会被 429。
MIN_INTERVAL_PER_CHAT = 0.4
# 「没有目标群」的变化最多重试几轮（映射可能还没写进表），超过就放弃并留痕。
MAX_NO_TARGET_ATTEMPTS = 3


class BroadcastError(Exception):
    """播报链路上的失败（映射表读不到等）。**消息里不许带凭据。**"""


def _retry_after(exc: BaseException) -> Optional[float]:
    """从 Telegram 429 异常里取 retry_after（秒）；取不到返回 None。"""
    value = getattr(exc, "retry_after", None)
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return None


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
        admin_status_copy_enabled: bool = False,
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
        # 状态变更播报的管理群副本开关（用户 2026-12-14）。默认关 = 2026-12-14 之前的行为。
        self.admin_status_copy_enabled = bool(admin_status_copy_enabled)
        # 同群最小发送间隔：chat_id → 上次发送完成的时间戳
        self._last_send_at: dict[str, float] = {}

    def _exceeded_threshold(self, project) -> bool:
        if project.status is None or project.status_changed_at is None:
            return False
        dwell_days = (datetime.now(timezone.utc) - project.status_changed_at).days
        threshold = self.per_status_thresholds.get(project.status.value, 14)
        return dwell_days > threshold

    async def _send_with_retry(self, chat_id: str | int, text: str) -> bool:
        """返回 True = 成功，False = 全部重试失败。失败时把最后一个异常存在 self._last_send_error。

        2026-12-09 之后补的两件事：
        - **同群最小间隔**（:data:`MIN_INTERVAL_PER_CHAT`）：多个项目同时播到同一个群时
          太快会被 Telegram 限流；
        - **识别 429 的 retry_after**：按对方给的时间退避，而不是固定的 1/2/4 秒。
        """
        last_error: Optional[BaseException] = None
        key = str(chat_id)
        # 首发 + len(retry_delays) 次重试
        for attempt in range(len(self.retry_delays) + 1):
            gap = time.monotonic() - self._last_send_at.get(key, 0.0)
            if gap < MIN_INTERVAL_PER_CHAT:
                await asyncio.sleep(MIN_INTERVAL_PER_CHAT - gap)
            try:
                await self.bot_service.send_message(chat_id, text)
                self._last_send_at[key] = time.monotonic()
                return True
            except Exception as e:  # noqa: BLE001
                last_error = e
                self._last_send_at[key] = time.monotonic()
                if attempt < len(self.retry_delays):
                    delay = self.retry_delays[attempt]
                    retry_after = _retry_after(e)
                    if retry_after is not None:
                        delay = max(delay, min(retry_after, 30.0))
                    await asyncio.sleep(delay)
        self._last_send_error = last_error
        return False

    def _is_deleted(self, project_id: str) -> bool:
        """这个项目是不是已被软删除。

        只认「真的返回 True」：测试里的 cache 常是 MagicMock，任何属性都是真值，
        宽松判断会把所有项目都当成已删除，整条播报链路被静默跳过。
        """
        checker = getattr(self.cache, "is_deleted", None) if self.cache is not None else None
        if not callable(checker):
            return False
        try:
            return checker(project_id) is True
        except Exception:  # noqa: BLE001 —— 判断不了就按未删除处理，不能吞掉播报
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

        # 已删除的项目一律不播报（删除发生在入队之后也要拦住）。
        # 只认「真的返回 True」：缓存对象在测试里常是 MagicMock，任何属性都是真值，
        # 用宽松判断会把所有项目都当成已删除、整条播报链路被静默跳过。
        if self._is_deleted(project.project_id):
            log.info("broadcast: %s 已删除，跳过播报", project.project_id)
            return {"sent": 0, "skipped": 1, "failed": 0, "deleted": True}

        try:
            mappings: list[Mapping] = await asyncio.to_thread(self.mapping_repo.load_all)
        except Exception as exc:  # noqa: BLE001
            # 2026-12-09 之前这里失败会退化成 mappings=[]，于是只发内部群、
            # sent>0 被记成成功并出队 —— 客户群永久漏发。现在直接抛错，
            # 让上层 requeue + 告警。
            log.error("broadcast: 映射表读取失败 project=%s：%s", project.project_id, exc)
            raise BroadcastError(f"映射表读取失败：{type(exc).__name__}") from exc

        enabled_mappings = {m.project_id: m for m in mappings if m.enabled}
        # 该项目的所有 enabled 映射：多群全发、chat_id 去重。
        proj_mappings = [
            m for m in mappings if m.enabled and m.project_id == project.project_id
        ]
        proj_mapping = (
            proj_mappings[0] if proj_mappings
            else enabled_mappings.get(project.project_id)
        )

        targets: list[tuple[str, Optional[Mapping]]] = []
        for m in proj_mappings:
            if not any(str(chat_id) == str(m.chat_id) for chat_id, _ in targets):
                targets.append((m.chat_id, m))
        # 2026-12-10：状态变更播报**只发项目关联的客户群**，不再抄送内部管理群。
        # 2026-12-14（用户拍板「还是都播报」）：管理群副本改由开关
        # ``admin_status_copy_enabled`` 控制，默认关 = 上面这条旧行为；
        # 打开后由 :meth:`_send_admin_copies` 单独发（不进 sent_customer_chats、
        # 不触发投放信息、不写客户群映射 last_error、失败不重试只留痕）。
        # 管理群的**告警**一条没动：发送失败 / 播报抛错 / 没有目标群放弃，
        # 仍然走 notify_admin 与 _alert_admin。
        # 全员播报（broadcast_all）与滞留提醒（broadcast_internal_only）照旧发内部群。

        if not targets:
            log.warning(
                "broadcast: %s 没有可播报的目标群（映射缺失或未启用）",
                project.project_id,
            )
            # 没有客户群映射：告警与留痕照旧（上层按 no_targets 重试/放弃），
            # 管理群副本照发（开关打开时）。
            admin_copied = await self._send_admin_copies(
                project, trigger=trigger, customer_chats=[],
            )
            return {
                "sent": 0, "skipped": 0, "failed": 0, "no_targets": True,
                "admin_copied": admin_copied,
            }

        # 播报**之前**记下这些群是否已经收到过「已上架」通报：
        # 只有「第一次收到已上架通报」的群才算「状态变成已上架」。
        prior_published = {
            str(chat_id)
            for chat_id, _ in targets
            if self._already_published(project.project_id, chat_id)
        }

        sent = 0
        failed = 0
        sent_customer_chats: list[str] = []
        now = datetime.now(timezone.utc)
        exceeded = self._exceeded_threshold(project)

        for chat_id, target_mapping in targets:
            is_customer = target_mapping is not None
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
                if is_customer:
                    sent_customer_chats.append(str(chat_id))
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

        # 管理群副本（开关打开才发）：在客户群之后、播报去重登记之外单独发，
        # 不计入 sent/failed，不影响上面的任何判定。
        admin_copied = await self._send_admin_copies(
            project, trigger=trigger,
            customer_chats=[str(chat_id) for chat_id, _ in targets],
        )

        if sent > 0:
            # 登记「本进程已成功播报过这条变化」：refresher 的 first_refresh 用它
            # 跳过已经播过的变化（重启后第一次刷新把新建项目再播一遍的那类双播）。
            broadcast_dedup.record_sent(project.project_id, project.status)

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

        log.info(
            "broadcast: project=%s status=%s sent=%d failed=%d",
            project.project_id,
            project.status.value if project.status else "UNKNOWN", sent, failed,
        )
        # 已上架通报**发出之后**才发投放信息（顺序硬要求）。
        await self._maybe_send_publish_info(
            project, sent_customer_chats, prior_published, trigger,
        )
        return {
            "sent": sent, "skipped": 0, "failed": failed,
            "sent_chats": sent_customer_chats,
            "admin_copied": admin_copied,
        }

    async def _send_admin_copies(
        self,
        project: Project,
        *,
        trigger: BroadcastTrigger,
        customer_chats: list[str],
    ) -> int:
        """状态变更播报的管理群副本（开关打开才发）。返回成功条数。

        发送与去重逻辑在 ``src/bot/admin_status_copy.py``（与 status_broadcast 那条
        路径共用）：不进 sent_customer_chats、不写客户群映射 last_error、不计入
        failed、不重试、一次变化恰好一条。
        """
        if not admin_copy.is_enabled(svc=self):
            return 0
        text = render_broadcast(
            project,
            Mapping(project_id=project.project_id, chat_id=""),
            datetime.now(timezone.utc),
            self._exceeded_threshold(project),
            trigger=trigger,
        )
        return await send_admin_copies(
            bot_service=self.bot_service,
            store=self.store,
            admin_chats=self.admin_broadcast_chats,
            customer_chats=customer_chats,
            project_id=project.project_id,
            status=project.status,
            status_code=project.status.value if project.status else "UNKNOWN",
            text=text,
        )

    def _already_published(self, project_id: str, chat_id: str | int) -> bool:
        """该群此前是否已经成功收到过该项目的「已上架」通报。"""
        try:
            last = self.store.latest_successful_broadcast(project_id, str(chat_id))
        except Exception:  # noqa: BLE001
            return False
        return bool(last) and last[0] == "PUBLISHED"

    async def _maybe_send_publish_info(
        self,
        project: Project,
        sent_customer_chats: list[str],
        prior_published: set[str],
        trigger: BroadcastTrigger,
    ) -> None:
        """已上架通报发出之后 → 自动把投放信息发到同一个客户群。

        publish_info_svc 由 main.py 挂上来（没挂 = 功能未启用）。任何异常都吞掉：
        自动发投放信息是附加动作，不能连累播报主流程。
        """
        svc = getattr(self, "publish_info_svc", None)
        if svc is None or not sent_customer_chats:
            return
        if trigger != BroadcastTrigger.STATUS_CHANGE:
            return
        first_time = [c for c in sent_customer_chats if c not in prior_published]
        if not first_time:
            return
        try:
            await svc.after_published_broadcast(project, sent_chats=first_time)
        except Exception:  # noqa: BLE001
            log.exception("broadcast: 自动发送投放信息失败 project=%s", project.project_id)

    async def broadcast_pending_changes(self, refresher: Any) -> dict:
        """把 refresher 待播队列里的状态变化发出去。

        - 发送成功的 → 出队
        - 发送失败的 → 留在队列里，下一轮重试
        - **没有目标群的** → 以前直接出队（静默丢）；现在最多重试
          :data:`MAX_NO_TARGET_ATTEMPTS` 轮（映射可能还没写进表），
          超过就放弃并写一条 broadcast_log 留痕。

        所有 refresh_now() 的调用方都该走这里：refresh_now() 会消费掉状态
        变化，任何一个调用方只播报自己关心的项目，其余项目的变化就被吃掉
        了 —— 客户群永远收不到那次播报。
        """
        sent = 0
        failed = 0
        for project in refresher.pending_changes.take():
            try:
                result = await self.broadcast_project(project)
            except Exception as exc:  # noqa: BLE001
                failed += 1
                attempts = refresher.pending_changes.requeue(project)
                log.warning(
                    "broadcast: %s 播报抛错（%s），已放回队列（第 %d 次）",
                    project.project_id, type(exc).__name__, attempts,
                )
                await self._alert_admin(
                    f"⚠ 播报出错: project={project.project_id} {type(exc).__name__}，已放回队列重试"
                )
                continue
            if result.get("sent", 0) > 0:
                sent += 1
                # 只摘掉这一条（同一个项目可能还压着别的变化）
                refresher.pending_changes.ack(project.project_id, status=project.status)
            elif result.get("deleted"):
                # 项目已被删除：直接出队，不重试、不告警。
                refresher.pending_changes.ack(project.project_id)
            elif result.get("failed", 0) > 0:
                failed += 1
                attempts = refresher.pending_changes.requeue(project)
                log.warning(
                    "broadcast: %s 发送失败，放回队列（第 %d 次）", project.project_id, attempts,
                )
            else:
                # sent==0 且 failed==0 → 没有目标群：以前直接出队，现在留痕 + 有限重试
                attempts = refresher.pending_changes.requeue(project)
                if attempts >= MAX_NO_TARGET_ATTEMPTS:
                    refresher.pending_changes.ack(project.project_id, status=project.status)
                    log.error(
                        "broadcast: %s 连续 %d 轮都没有可播报的目标群，放弃并留痕",
                        project.project_id, attempts,
                    )
                    self.store.log_broadcast(
                        project_id=project.project_id,
                        chat_id="",
                        status_code=project.status.value if project.status else "UNKNOWN",
                        message_text="",
                        sent_at=datetime.now(timezone.utc),
                        success=False,
                        error=f"没有可播报的目标群（映射缺失或未启用），重试 {attempts} 轮后放弃",
                    )
                    await self._alert_admin(
                        f"⚠ 播报放弃: project={project.project_id} 连续 {attempts} 轮没有可播报的目标群"
                    )
                else:
                    log.warning(
                        "broadcast: %s 没有可播报的目标群，第 %d 轮重试",
                        project.project_id, attempts,
                    )
        return {"sent": sent, "failed": failed}

    async def broadcast_project_now(
        self, refresher: Any, project: Project,
        *, trigger: BroadcastTrigger = BroadcastTrigger.STATUS_CHANGE,
    ) -> dict:
        """立刻播报某个项目；**播报成功才出队**（失败留在队列里，下轮重试）。

        2026-12-09 之前这里是「先 ack 再播报」：播报一旦抛异常（在架监控那边还
        被 `except Exception: pass` 吞掉），这个变化就永久丢了。
        """
        try:
            result = await self.broadcast_project(project, trigger=trigger)
        except Exception as exc:  # noqa: BLE001
            attempts = refresher.pending_changes.requeue(project)
            log.exception(
                "broadcast: %s 立即播报抛错，已放回队列（第 %d 次）",
                project.project_id, attempts,
            )
            await self._alert_admin(
                f"⚠ 立即播报出错: project={project.project_id} {type(exc).__name__}，已放回队列重试"
            )
            return {"sent": 0, "skipped": 0, "failed": 1}
        if result.get("deleted"):
            # 项目已删除：不重试、不告警，直接出队。
            refresher.pending_changes.ack(project.project_id)
            return result
        if result.get("sent", 0) > 0 and result.get("failed", 0) == 0:
            refresher.pending_changes.ack(project.project_id, status=project.status)
        else:
            attempts = refresher.pending_changes.requeue(project)
            log.warning(
                "broadcast: %s 立即播报未成功（sent=%s failed=%s），放回队列（第 %d 次）",
                project.project_id, result.get("sent"), result.get("failed"), attempts,
            )
            await self._alert_admin(
                f"⚠ 立即播报未成功: project={project.project_id} "
                f"sent={result.get('sent')} failed={result.get('failed')}，已放回队列重试"
            )
        return result

    async def _alert_admin(self, text: str) -> None:
        """播报链路出错时告警管理员（私聊 admin_chat_id）。

        告警本身失败不能影响主流程（否则一条告警发不出去就把播报也卡住）。
        整段按 MarkdownV2 转义：编号里的 ``-`` 是保留字符。
        """
        try:
            from src.bot.notifications import notify_admin
            from src.bot.templates import escape_markdown_v2
            await notify_admin(self.bot_service, self.admin_chat_id, escape_markdown_v2(text))
        except Exception:  # noqa: BLE001
            log.exception("broadcast: 管理员告警发送失败：%s", text)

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
        except Exception as exc:  # noqa: BLE001
            # 以前这里失败会退化成 mappings=[]，于是每个项目都只发内部群并被记成成功 ——
            # 客户群整轮漏发。现在直接放弃这一轮（不假装成功）。
            log.error("broadcast_all: 映射表读取失败，本轮不播报：%s", exc)
            return {"sent": 0, "skipped": 0, "failed": 0, "dryrun": dryrun,
                    "error": f"映射表读取失败：{type(exc).__name__}"}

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
