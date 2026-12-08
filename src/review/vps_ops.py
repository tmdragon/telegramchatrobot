"""VPS 侧操作：输入通道自检、下载 AAB、回传校验。

从 :mod:`src.review.worker` 拆出来的（worker 只负责编排步骤状态）。
远程桌面实例由调用方传进来——这里只管「敲什么命令、等什么回执、怎么比对」。

输入通道自检（canary）：VPS 上的微软拼音会吃掉带 Shift 的字符之后的字母，而
``Ctrl+Space`` 是**双向开关**，不能盲按。所以先敲一条只带令牌的 curl：收到回执说明
命令原样到了 VPS；收不到就按一次 ``Ctrl+Space`` 再试。三次里覆盖开/关两种状态。
"""
from __future__ import annotations

import asyncio
import logging
import re

from src.review.console import ConsoleError, focus_console
from src.review.vps_report import (
    KIND_CANARY,
    KIND_REPORT,
    ReportRegistry,
    TokenError,
    mint_token,
)

log = logging.getLogger(__name__)

CANARY_TIMEOUT = 25.0
# AAB 60MB 走代理约 1–2 分钟；留足余量，超时就当失败。
REPORT_TIMEOUT = 900.0

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class VpsError(Exception):
    """VPS 侧失败。**消息里不许带分享链接、key、访问密码、带签名的下载链接。**"""


class VpsOps:
    def __init__(self, *, registry: ReportRegistry, secret: str, callback_base: str) -> None:
        self._registry = registry
        self._secret = secret or ""
        self._base = (callback_base or "").rstrip("/")

    # ---------- 回调地址 ----------

    def callback_url(self, kind: str, task_id: str) -> str:
        if not self._base:
            raise VpsError("回调 base URL 没配置")
        return f"{self._base}/api/review/vps-{kind}/{task_id}"

    def _canary_command(self, token: str, task_id: str) -> str:
        return (
            "curl.exe -sS -o NUL -X POST "
            f"-H 'X-Vps-Report-Token: {token}' "
            f"'{self.callback_url('canary', task_id)}'"
        )

    # ---------- 输入通道自检 ----------

    async def ensure_clean_input(self, desktop, task_id: str) -> None:
        """敲一条只带令牌的 curl，确认命令原样到了 VPS；不通就切一次输入法再试。

        失败时把「服务端到底收没收到请求」写进报错里（:meth:`ReportRegistry.arrivals`）：
        一次都没收到 = 命令没敲进控制台或 VPS 上的 curl 没发出去/网络不通；
        收到了但全被拒 = 令牌或任务对不上。原来只有一句「回执一直没到」，没法定位。
        """
        # 先把 PowerShell 控制台开出来并拿到焦点，否则敲的字符根本没人接：
        # 命令没进控制台，回执自然永远不来（2026-12-08 线上首次实跑就栽在这）。
        try:
            await focus_console(desktop)
        except ConsoleError as exc:
            raise VpsError(str(exc)) from exc
        self._registry.reset_arrivals(task_id, KIND_CANARY)
        for attempt in range(3):
            try:
                token = mint_token(self._secret, task_id, KIND_CANARY)
            except TokenError as exc:
                raise VpsError(str(exc)) from exc
            self._registry.expect(task_id, KIND_CANARY)
            await desktop.type_command(self._canary_command(token, task_id))
            await desktop.press("Enter")
            got = await self._registry.wait(task_id, KIND_CANARY, CANARY_TIMEOUT)
            self._registry.forget(task_id, KIND_CANARY)
            if got is not None:
                log.info("review-worker: 输入通道自检通过（第 %d 次）", attempt + 1)
                return
            stats = self._registry.arrivals(task_id, KIND_CANARY)
            log.warning(
                "review-worker: canary 第 %d 次没等到回执（服务端收到 %d 次，其中被拒 %d 次）",
                attempt + 1, stats["total"], stats["rejected"],
            )
            if attempt < 2:
                # Ctrl+Space 是双向开关：三次尝试覆盖「开」和「关」两种状态。
                await desktop.press("Control+Space")
                await asyncio.sleep(1.5)
        raise VpsError(self._canary_failure(task_id))

    def _canary_failure(self, task_id: str) -> str:
        """把「没收到 / 收到但被拒 / 收到过但没等到」三种情况分开写。"""
        stats = self._registry.arrivals(task_id, KIND_CANARY)
        if stats["total"] == 0:
            return (
                "输入通道自检失败：服务端一次都没收到 canary 请求——"
                "命令没敲进控制台，或 VPS 上的 curl 没发出去 / 网络不通"
            )
        if stats["accepted"] == 0:
            return (
                f"输入通道自检失败：服务端收到 {stats['total']} 次 canary 请求但全部被拒"
                "（令牌无效、已用过，或任务不存在）"
            )
        return "输入通道自检失败：服务端收到过 canary 请求，但回执没等到（疑似令牌已被消费或超时）"

    # ---------- 下载 + 回传 ----------

    def _download_command(self, *, url: str, filename: str, token: str, task_id: str) -> str:
        target = f"C:\\aab\\{filename}"
        callback = self.callback_url("report", task_id)
        header = f"-H 'X-Vps-Report-Token: {token}'"
        return (
            f"$p='{target}'; "
            "$ErrorActionPreference='Stop'; "
            "New-Item -ItemType Directory -Force -Path 'C:\\aab' | Out-Null; "
            f"curl.exe -fSL --retry 3 -o $p '{url}'; "
            "if ($LASTEXITCODE -ne 0) { "
            f"curl.exe -sS -o NUL -X POST {header} -d 'error=download_failed' '{callback}'; "
            "throw 'download failed' }; "
            "$f=Get-Item $p; "
            "$h=(Get-FileHash $p -Algorithm SHA256).Hash; "
            f"curl.exe -sS -o NUL -X POST {header} "
            "-d ('size='+$f.Length) -d ('sha256='+$h) "
            f"'{callback}'"
        )

    async def download_and_report(self, desktop, task_id: str, link: dict) -> dict:
        try:
            token = mint_token(self._secret, task_id, KIND_REPORT)
        except TokenError as exc:
            raise VpsError(str(exc)) from exc
        command = self._download_command(
            url=str(link["url"]),
            filename=str(link["filename"]),
            token=token,
            task_id=task_id,
        )
        self._registry.expect(task_id, KIND_REPORT)
        await desktop.type_command(command)
        await desktop.press("Enter")
        payload = await self._registry.wait(task_id, KIND_REPORT, REPORT_TIMEOUT)
        self._registry.forget(task_id, KIND_REPORT)
        if payload is None:
            raise VpsError("下载结果回执超时")
        # 下载失败要算在下载这一步头上，不能拖到校验那步才发现。
        if payload.get("error"):
            raise VpsError(f"VPS 报告失败：{payload['error']}")
        return payload

    # ---------- 校验 ----------

    @staticmethod
    def verify(payload: dict, link: dict) -> None:
        """以 gp-packer 返回的权威 size / sha256 为准。"""
        if payload.get("error"):
            raise VpsError(f"VPS 报告失败：{payload['error']}")
        sha = str(payload.get("sha256") or "")
        if not _SHA256_RE.match(sha):
            raise VpsError("回执里的 sha256 格式不对")
        try:
            size = int(payload.get("size"))
        except (TypeError, ValueError):
            raise VpsError("回执里的 size 不是整数") from None
        expected_size = int(link["size"])
        if size != expected_size:
            raise VpsError(f"文件大小不符：{size} != {expected_size}")
        expected_sha = str(link["sha256"]).upper()
        if sha.upper() != expected_sha:
            raise VpsError("SHA256 与后台权威值不符")
