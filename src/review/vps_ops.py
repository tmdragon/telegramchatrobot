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
from src.review.ime import check_command, has_chinese_ime, remove_command
from src.review.vps_report import (
    KIND_CANARY,
    KIND_IME_CHECK,
    KIND_IME_REMOVE,
    KIND_REPORT,
    ReportRegistry,
    TokenError,
    mint_token,
)

log = logging.getLogger(__name__)

CANARY_TIMEOUT = 25.0
# AAB 60MB 走代理约 1–2 分钟；留足余量，超时就当失败。
REPORT_TIMEOUT = 900.0
# 输入法检查/移除只是查一次语言列表再 curl 一下；给 40 秒足够走完三轮兜底。
IME_TIMEOUT = 40.0
# 敲键间隔（毫秒）。前两次用默认速度，第三次起放慢——远程桌面丢字符时，慢一点比再切一次
# 输入法更管用（2026-12-13 VPS-008 / VPS-027 三次尝试服务端 0 次请求，敲键本身就没进控制台）。
TYPING_DELAY = 120
TYPING_DELAY_SLOW = 220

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
            await desktop.type_command(
                self._canary_command(token, task_id), delay=self._delay_for(attempt)
            )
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
                await self._recover(desktop, attempt)
        raise VpsError(self._canary_failure(task_id))

    def _canary_failure(self, task_id: str) -> str:
        """把「没收到 / 收到但被拒 / 收到过但没等到」三种情况分开写。"""
        stats = self._registry.arrivals(task_id, KIND_CANARY)
        if stats["total"] == 0:
            return (
                "输入通道自检失败：服务端 0 次请求——canary 命令没敲进控制台，"
                "或 VPS 上的 curl 发不出去 / 网络不通"
                "（已试 3 次：切一次输入法 → 重新聚焦控制台并放慢敲键）"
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

    # ---------- 恢复动作 ----------

    def _delay_for(self, attempt: int) -> int:
        """第 3 次尝试起把敲键放慢。"""
        return TYPING_DELAY if attempt < 2 else TYPING_DELAY_SLOW

    async def _recover(self, desktop, attempt: int) -> None:
        """重试之前的恢复动作，一次比一次重。

        - 第 1 次失败：``Ctrl+Space`` 切一次输入法（它是**双向开关**，不能盲按）；
        - 第 2 次失败：重新聚焦控制台——:func:`focus_console` 会重新按深蓝像素找控制台、
          点正文拿焦点、清掉残留半行；控制台没开时它还会用键盘把控制台**重开**。
          之后把敲键放慢（换一种输入节奏）。
        """
        if attempt == 0:
            await desktop.press("Control+Space")
            await asyncio.sleep(1.5)
            return
        try:
            await focus_console(desktop)
        except ConsoleError:
            # 聚焦失败也照原样再试一次：真正的失败原因由最终报错写清楚。
            log.warning("review-worker: 重新聚焦控制台失败，照原样再试一次")

    # ---------- 输入法前置检查 ----------

    async def ensure_english_ime(self, desktop, task_id: str) -> dict:
        """敲业务命令之前：机器上有中文输入法就先移除、只留英文；没有就**什么都不改**。

        返回 ``{"langs", "tips", "before", "before_tips", "changed"}``。

        判定是两条口径合起来（见 :mod:`src.review.ime`）：语言列表里有 ``zh*``，
        **或者**输入法 TIP 里带中文布局编号（第三方输入法挂在语言项下时能抓到）。

        移除之后**另外再敲一次只读检查复核**，不采信移除命令自己的回报；
        复核仍有中文就抛 :class:`VpsError`，**绝不让任务接着去敲业务命令**。
        """
        try:
            await focus_console(desktop)
        except ConsoleError as exc:
            raise VpsError(str(exc)) from exc

        checked = await self._ime_round(desktop, task_id, KIND_IME_CHECK, check_command, "检查")
        before = str(checked.get("langs") or "")
        before_tips = str(checked.get("tips") or "")
        if not has_chinese_ime(before, before_tips):
            log.info(
                "review-worker: 输入法检查通过（langs=%s tips=%s），没有中文输入法，什么都不改",
                before, before_tips,
            )
            return {
                "langs": before, "tips": before_tips,
                "before": before, "before_tips": before_tips,
                "changed": False,
            }

        log.warning(
            "review-worker: 检测到中文输入法（langs=%s tips=%s），移除并只保留英文",
            before, before_tips,
        )
        await self._ime_round(desktop, task_id, KIND_IME_REMOVE, remove_command, "移除")
        # 独立复核：再敲一次只读检查，不复用移除命令自己的回报。
        verified = await self._ime_round(desktop, task_id, KIND_IME_CHECK, check_command, "复核")
        after = str(verified.get("langs") or "")
        after_tips = str(verified.get("tips") or "")
        if has_chinese_ime(after, after_tips):
            raise VpsError(
                f"移除中文输入法后复核仍发现中文（langs={after} tips={after_tips}），"
                "不能继续敲业务命令"
            )
        log.warning("review-worker: 中文输入法已移除并复核（%s → %s）", before, after)
        return {
            "langs": after, "tips": after_tips,
            "before": before, "before_tips": before_tips,
            "changed": True,
        }

    async def _ime_round(self, desktop, task_id: str, kind: str, build, label: str) -> dict:
        """敲一条命令、等回执；收不到就先做恢复动作再试（共 3 次）。"""
        self._registry.reset_arrivals(task_id, kind)
        for attempt in range(3):
            try:
                token = mint_token(self._secret, task_id, kind)
            except TokenError as exc:
                raise VpsError(str(exc)) from exc
            self._registry.expect(task_id, kind)
            await desktop.type_command(
                build(token=token, url=self.callback_url(kind, task_id)),
                delay=self._delay_for(attempt),
            )
            await desktop.press("Enter")
            got = await self._registry.wait(task_id, kind, IME_TIMEOUT)
            self._registry.forget(task_id, kind)
            if got is not None:
                error = str(got.get("error") or "").strip()
                if error:
                    raise VpsError(f"输入法{label}失败：VPS 回报 {error}")
                return got
            stats = self._registry.arrivals(task_id, kind)
            log.warning(
                "review-worker: 输入法%s第 %d 次没等到回执（服务端收到 %d 次，其中被拒 %d 次）",
                label, attempt + 1, stats["total"], stats["rejected"],
            )
            if attempt < 2:
                await self._recover(desktop, attempt)
        raise VpsError(self._ime_failure(task_id, kind, label))

    def _ime_failure(self, task_id: str, kind: str, label: str) -> str:
        """把三种情况分开写——**不要混成一句**。

        「0 次请求」这一档要特别写清：调用方（worker）在这之前已经跑过输入通道自检，
        短命令能到、长命令没到，说明问题不在网络，而在这条长命令本身没被执行。
        """
        stats = self._registry.arrivals(task_id, kind)
        if stats["total"] == 0:
            return (
                f"输入法{label}失败：服务端 0 次请求——这条命令没在 VPS 上执行"
                "（输入通道自检已通过：短命令能到，长命令没到；多半是长命令被输入法/Shift "
                "吞掉字符后变成 PowerShell 语法错误），或 VPS 上的 curl 发不出去 / 网络不通"
            )
        if stats["accepted"] == 0:
            return (
                f"输入法{label}失败：服务端收到 {stats['total']} 次请求但全部被拒"
                "（令牌无效、已用过，或任务不存在）"
            )
        return f"输入法{label}失败：服务端收到过请求，但回执没等到（疑似令牌已被消费或超时）"
