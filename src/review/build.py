"""AAB 构建编排：拿不到下载链接时向 gp-packer 发起一次构建，并等它的终态结果。

流程（每个任务最多一条 :class:`~src.models.review.ReviewBuild`）：

1. :meth:`BuildCoordinator.ensure_build` —— 没有记录才 ``POST /api/v1/builds``；已有记录
   直接复用，所以 worker 重启、任务被重新扫到都**不会重复发起**。409（该 appid 已有构建
   在跑）时不重发，改为从构建列表里领养那一条。
2. 等结果有两条路：对方 webhook 回调（:mod:`src.web.routes.review_build_callback`），或者
   :meth:`BuildCoordinator.poll_or_timeout` 兜底轮询 ``GET /api/v1/builds/<id>``——对方只
   投递一次、可能投递失败，所以轮询是必须有的。
3. 终态后：succeeded → :meth:`BuildCoordinator.fetch_link` 取权威的 url/size/sha256；
   failed/canceled → 抛 :class:`BuildError`，由 worker 把步骤落失败，**不自动重试**。

令牌与回调地址校验、终态结果落库在 :mod:`src.review.build_callback`。
下载链接是凭据，**不落库**：每次续跑现取，校验也以那次返回的值为准。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any, Optional

from src.gp_packer_builds import BUILD_TERMINAL_STATUSES, build_status
from src.gp_packer_errors import (
    GpPackerAuthError,
    GpPackerConflict,
    GpPackerError,
    GpPackerRateLimited,
)
from src.models.review import ReviewBuild
from src.review.build_callback import apply_result, build_callback_url, mint_callback_token
from src.review.build_link import LinkError, fetch_authoritative_link
from src.store.review_build import ReviewBuildStore

log = logging.getLogger(__name__)

BUILD_TYPE = "aab"

# 兜底轮询：worker 每 60 秒扫一次，所以每个任务每分钟最多 1 次 GET；
# 每轮最多轮询 MAX_POLLS_PER_RUN 个任务 —— 远低于对方 60 次/分钟的限流。
POLL_INTERVAL_SECONDS = 60
MAX_POLLS_PER_RUN = 3
# 构建总时长上限：超过就判失败（不自动重试），避免任务永远挂着。
BUILD_TIMEOUT_SECONDS = 1800


class BuildError(Exception):
    """构建链路上的失败。**消息里不许带令牌、下载链接、访问密码。**"""


class BuildCoordinator:
    """发起构建、等结果、取权威链接。worker 和回调接口共用。"""

    def __init__(
        self,
        *,
        store: ReviewBuildStore,
        gp_packer,
        callback_base_url: str,
        build_type: str = BUILD_TYPE,
    ) -> None:
        self.store = store
        self._gp = gp_packer
        self._base = callback_base_url or ""
        self._build_type = build_type

    # ---------- 发起 ----------

    async def ensure_build(
        self, *, task_id: str, appid: str, retry: bool = False
    ) -> ReviewBuild:
        """确保这个任务有一条构建记录；已有就直接复用（**不重复发起**）。

        ``retry=True``（用户点了「重试」）时先丢掉旧记录：上次可能是 403 被拒、
        或构建超时，旧记录留着只会让这次重试又走回老路。
        """
        if retry:
            self.store.delete(task_id)
        existing = self.store.get(task_id)
        if existing is not None:
            return existing
        token, token_hash = mint_callback_token()
        try:
            callback_url = build_callback_url(self._base, task_id, token)
        except ValueError as exc:
            raise BuildError(str(exc)) from exc
        try:
            created = await self._gp.create_build(
                appid, build_type=self._build_type, callback_url=callback_url
            )
        except GpPackerConflict:
            return await self._adopt(task_id, appid, token_hash)
        except GpPackerAuthError as exc:
            raise BuildError(
                await _auth_failure("发起构建", exc, self._gp)
            ) from exc
        except GpPackerRateLimited as exc:
            raise BuildError("gp-packer 限流（429），构建没发出去") from exc
        except GpPackerError as exc:
            raise BuildError(f"发起构建失败：{exc}") from exc

        return self.store.save(
            ReviewBuild(
                task_id=task_id,
                appid=appid,
                build_type=self._build_type,
                build_id=_as_int(created.get("id")),
                callback_token_hash=token_hash,
                status=build_status(created) or "queued",
                version_code=_as_int(created.get("version_code")),
            )
        )

    async def _adopt(self, task_id: str, appid: str, token_hash: str) -> ReviewBuild:
        """409：同 appid 已有构建在跑。领养它，绝不再发一次。"""
        try:
            builds = await self._gp.list_builds()
        except GpPackerError as exc:
            raise BuildError(f"409 之后查不到在跑的构建：{exc}") from exc
        candidates = [
            item for item in builds if str(item.get("appid") or "").lower() == appid.lower()
        ]
        if not candidates:
            raise BuildError("409 之后在构建列表里找不到该 appid 的构建")
        newest = candidates[0]  # 对方文档：最新在前
        row = ReviewBuild(
            task_id=task_id,
            appid=appid,
            build_type=self._build_type,
            build_id=_as_int(newest.get("id")),
            callback_token_hash=token_hash,
            status=build_status(newest) or "queued",
            version_code=_as_int(newest.get("version_code")),
            adopted=True,  # 别人的构建，回调不会打给我们 → 只能轮询
        )
        if build_status(newest) in BUILD_TERMINAL_STATUSES:
            return apply_result(self.store, row, newest)
        return self.store.save(row)

    # ---------- 等结果 ----------

    async def poll_or_timeout(self, task_id: str) -> Optional[ReviewBuild]:
        """轮询一次。返回终态行；还没终态返回 None；超总时长抛 BuildError。"""
        row = self.store.get(task_id)
        if row is None:
            raise BuildError("任务没有构建记录")
        if row.result_received:
            return row
        if _age_seconds(row) > BUILD_TIMEOUT_SECONDS:
            raise BuildError(f"等了 {BUILD_TIMEOUT_SECONDS // 60} 分钟还没等到构建终态")
        if row.build_id is None:
            raise BuildError("构建记录里没有构建 id")
        try:
            payload = await self._gp.get_build(row.build_id)
        except GpPackerRateLimited:
            log.warning("review-build: 轮询被限流，下一轮再试")
            return None
        except GpPackerAuthError as exc:
            raise BuildError(
                await _auth_failure("查构建状态", exc, self._gp)
            ) from exc
        except GpPackerError as exc:
            # 网络抖动不该判任务失败：下一轮再试，超总时长才失败。
            log.warning("review-build: 轮询失败，下一轮再试：%s", exc)
            return None

        status = build_status(payload)
        if status not in BUILD_TERMINAL_STATUSES:
            if status and status != row.status:
                row.status = status
                self.store.touch(row)
            return None
        return apply_result(self.store, row, payload)

    # ---------- 终态之后 ----------

    async def fetch_link(self, row: ReviewBuild) -> dict:
        """succeeded 之后取权威下载地址、size、sha256（现取现用，不落库）。"""
        try:
            return await fetch_authoritative_link(self._gp, row)
        except LinkError as exc:
            raise BuildError(str(exc)) from exc

    def mark_consumed(self, row: ReviewBuild) -> None:
        """worker 已按终态结果处置过（续跑或判失败）——之后不再为它轮询。"""
        row.consumed = True
        row.updated_at = datetime.now(timezone.utc)
        self.store.save(row)


def _as_int(value: Any) -> Optional[int]:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


async def _auth_failure(action: str, exc: GpPackerAuthError, gp) -> str:
    """401/403 的报错：把对方原话和当前 token 的授权一起写出来。

    2026-12-08 线上踩过：403 一律被写成「token 可能没有 builds 授权」，但事后只读查
    ``GET /api/v1/me`` 发现 token 是有 ``builds:*`` 的——真正原因当时没留下来。
    这里只发一次只读的 ``/api/v1/me``（不发起构建），把证据钉在报错里。
    """
    detail = (getattr(exc, "detail", None) or "").strip()
    grants = ""
    try:
        me = await gp.get_me()
        if isinstance(me, dict):
            grants = ",".join(str(g) for g in (me.get("grants") or []))
    except Exception:  # noqa: BLE001 —— 查不到就如实说查不到，不影响主报错
        grants = ""
    parts = [f"gp-packer 拒绝{action}（HTTP {exc.status}）"]
    parts.append(f"对方返回：{detail[:120]}" if detail else "对方没给 detail")
    parts.append(f"当前 token 授权：{grants}" if grants else "当前 token 授权：查不到（/api/v1/me 不可用）")
    return "；".join(parts)


def _age_seconds(row: ReviewBuild) -> float:
    if row.requested_at is None:
        return 0.0
    return (datetime.now(timezone.utc) - row.requested_at).total_seconds()
