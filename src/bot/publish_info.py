"""已上架通报发出之后，自动把该项目的投放信息发到同一个客户群。

触发与顺序（用户 2026-12-10 定的口径；本模块只负责「通报发出之后」这一段）：

- 调用方（``BroadcastSvc.broadcast_project``）在**已上架通报真的发到客户群之后**
  才调 :meth:`PublishInfoService.after_published_broadcast`，并传入**成功收到通报的
  客户群 chat_id**。通报没发成功（无 enabled 群 / 发送失败）→ ``sent_chats`` 为空
  → 本模块什么都不发。
- hash 值缺失 → 向 gp-packer 取 ``properties.keyhash`` 当作 hash 值（见
  :mod:`src.bot.hash_backfill`，与 ``/refresh-hash`` 同一口径），原样回写到项目表
  「hash值」列（只写这一列，同一项目不重复写）。
- 拉 hash 失败（接口报错 / 超时 / 限流 / 项目不在 server / 返回里没有 keyhash）
  → **只在管理群报错**，客户群不发任何东西；**不退回 jks_sha256 兜底**。
- 除 hash 之外其它字段有缺 → **只在管理群报错**，客户群不发任何东西。

开关：环境变量 ``CHECKGPROBOT_AUTO_PUBLISH_INFO``（默认关闭；``1/true/yes/on`` 才生效）。
"""
from __future__ import annotations

import logging
import os
from typing import Any, Optional

from src.bot.delivery_info import (
    collect_fields,
    missing_fields,
    missing_labels,
    render_delivery_info,
)
from src.bot.hash_backfill import fetch_keyhash, write_hash_value
from src.models.status import StatusCode

log = logging.getLogger(__name__)

AUTO_INFO_ENV = "CHECKGPROBOT_AUTO_PUBLISH_INFO"
_TRUTHY = {"1", "true", "yes", "on"}


def is_enabled() -> bool:
    """环境变量开关；默认关闭，部署前不生效。"""
    return (os.environ.get(AUTO_INFO_ENV) or "").strip().lower() in _TRUTHY


def _err(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


def _dedup(chat_ids) -> list[str]:
    out: list[str] = []
    for cid in chat_ids or []:
        s = str(cid).strip()
        if s and s not in out:
            out.append(s)
    return out


async def _send_plain(bot_service: Any, chat_id: str, text: str) -> None:
    """纯文本发送（投放信息值里有 . : 等 MarkdownV2 保留字符，不能带 parse_mode）。"""
    fn = getattr(bot_service, "send_message_plain", None)
    if fn is not None:
        await fn(chat_id, text)
        return
    app = getattr(bot_service, "_app", None)
    if app is None:
        raise RuntimeError("BotService not started")
    await app.bot.send_message(chat_id=chat_id, text=text)


class PublishInfoService:
    """自动发送投放信息。依赖全部可选注入，缺一个就走对应失败路径（只报管理群）。"""

    def __init__(
        self,
        *,
        bot_service: Any,
        gp_packer_client: Any = None,
        sheet_repo: Any = None,
        cache: Any = None,
        admin_broadcast_chats: Optional[list[str]] = None,
        admin_chat_id: Any = 0,
    ) -> None:
        self.bot_service = bot_service
        self.gp_packer_client = gp_packer_client
        self.sheet_repo = sheet_repo
        self.cache = cache
        self.admin_broadcast_chats = list(admin_broadcast_chats or [])
        self.admin_chat_id = admin_chat_id
        # 同一进程内同一个项目只处理一次（避免重复发、重复写表）
        self._handled: set[str] = set()

    # ---------- 入口 ----------

    async def after_published_broadcast(self, project: Any, *, sent_chats) -> dict:
        """已上架通报发出之后调用。``sent_chats`` = 成功收到通报的客户群。"""
        if not is_enabled():
            return {"skipped": "disabled"}
        if project is None or getattr(project, "status", None) != StatusCode.PUBLISHED:
            return {"skipped": "not_published"}
        chats = _dedup(sent_chats)
        if not chats:
            # 通报没发出去 → 不发投放信息（通报失败本身已有告警）
            return {"skipped": "no_broadcast"}
        pid = project.project_id
        if pid in self._handled:
            return {"skipped": "already_handled"}
        self._handled.add(pid)
        try:
            return await self._run(project, chats)
        except Exception as e:  # noqa: BLE001 —— 自动发送不能连累播报主流程
            log.exception("auto publish info crashed (project=%s)", pid)
            await self._alert_admin(pid, "自动发送投放信息出错", _err(e))
            return {"sent": 0, "failed": 0, "error": _err(e)}

    # ---------- 主流程 ----------

    async def _run(self, project: Any, chats: list[str]) -> dict:
        pid = project.project_id
        found = collect_fields(project)

        if not found.get("hash_value"):
            ok, reason, fetched = await self._fill_hash(project)
            if not ok:
                await self._alert_admin(pid, "hash值 自动拉取失败", reason)
                return {"sent": 0, "failed": 0, "skipped": "hash_fetch_failed"}
            found = collect_fields(project)
            if not found.get("hash_value"):
                # cache / 就地对象没同步时的兜底：直接用刚拉到的值
                found["hash_value"] = fetched

        missing = missing_fields(found)
        if missing:
            await self._alert_admin(
                pid, "投放信息字段缺失", f"缺失 {missing_labels(missing)}（hash值 已自动补齐）"
            )
            return {"sent": 0, "failed": 0, "skipped": "missing_fields"}

        text = render_delivery_info(pid, found)
        sent = 0
        failed = 0
        for chat_id in chats:
            try:
                await _send_plain(self.bot_service, chat_id, text)
                sent += 1
            except Exception:  # noqa: BLE001
                failed += 1
                log.exception("auto publish info send failed (project=%s chat=%s)", pid, chat_id)
        if failed:
            await self._alert_admin(pid, "投放信息发送失败", f"sent={sent} failed={failed}")
        return {"sent": sent, "failed": failed}

    async def _fill_hash(self, project: Any) -> tuple[bool, str, str]:
        """拉 properties.keyhash 并回写表格。返回 ``(成功, 失败原因, 拉到的值)``。"""
        value, reason = await fetch_keyhash(self.gp_packer_client, project.project_id)
        if not value:
            return False, reason, ""
        wrote, write_reason = await write_hash_value(
            project, value, sheet_repo=self.sheet_repo, cache=self.cache,
        )
        if not wrote:
            # 回写失败不阻断发送（值已经拿到了），但要让管理群知道表格没写进去
            await self._alert_admin(project.project_id, "hash值 回写表格失败", write_reason)
        return True, "", value

    # ---------- 管理群告警 ----------

    def _admin_targets(self) -> list[str]:
        targets = _dedup(self.admin_broadcast_chats)
        if not targets:
            try:
                aid = int(self.admin_chat_id or 0)
            except (TypeError, ValueError):
                aid = 0
            if aid > 0:
                targets = [str(aid)]
        return targets

    async def _alert_admin(self, project_id: str, title: str, reason: str) -> None:
        """只在管理群报错；客户群一条都不发。"""
        text = (
            "⚠ 自动发送投放信息失败\n"
            f"项目：{project_id}\n"
            f"原因：{title}\n"
            f"详情：{reason}"
        )
        targets = self._admin_targets()
        if not targets:
            log.warning("auto publish info: 没有告警目标 project=%s %s %s", project_id, title, reason)
            return
        for chat_id in targets:
            try:
                await _send_plain(self.bot_service, chat_id, text)
            except Exception:  # noqa: BLE001
                log.exception("auto publish info: 管理群告警发送失败 chat=%s", chat_id)
