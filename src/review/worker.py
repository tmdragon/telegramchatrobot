"""提审自动化 worker：串行领取任务，在项目 VPS 上下载 AAB 并校验，然后停下等人工上传。

边界（2026-12-08 用户拍板）：

- 自动化到 ``verify_sha256`` 为止。Play Console 上传**保持人工**：步骤置 ``blocked_human``，
  任务回 ``waiting_human``。全程不碰 Google 账号、密码、MFA、cookie。
- **串行**：一次只跑一个任务（APScheduler ``max_instances=1`` + 进程内锁双保险）。
- 领取条件：任务 ``waiting_human`` 且**还没有任何步骤**，并且同项目没有别的任务已经开过工。
  后一条是为了防「重复点创建任务」留下的重复任务把同一台 VPS 跑好几遍。
- 失败不重试：任务落到 ``failed``，要重来得人工新建任务——避免自动化在坏状态下反复折腾 VPS。

输入通道自检（canary）：VPS 上的微软拼音会吃掉带 Shift 的字符之后的字母，而 ``Ctrl+Space``
是**双向开关**，不能盲按。所以先敲一条只带令牌的 curl：收到回执说明命令原样到了 VPS；
收不到就按一次 ``Ctrl+Space`` 再试。三次里覆盖开/关两种状态。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable

from src.models.review import ReviewStep, ReviewTask
from src.review.console import ConsoleError, focus_console
from src.review.vps_report import (
    KIND_CANARY,
    KIND_REPORT,
    ReportRegistry,
    TokenError,
    mint_token,
)

log = logging.getLogger(__name__)

STEP_KEYS = (
    "resolve_inputs",
    "open_remote_desktop",
    "download_aab_on_vps",
    "verify_sha256",
    "upload_to_play_console",
    "submit_for_review",
)
# 前四步由 worker 自动完成；后两步等人工。
AUTOMATED_STEP_KEYS = STEP_KEYS[:4]
UPLOAD_STEP_KEY = "upload_to_play_console"

ACTOR = "review-worker"

CANARY_TIMEOUT = 25.0
# AAB 60MB 走代理约 1–2 分钟；留足余量，超时就当失败。
REPORT_TIMEOUT = 900.0

_URL_RE = re.compile(r"https?://\S+")
_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class WorkerError(Exception):
    """worker 侧的失败。**消息里不许带分享链接、key、访问密码、带签名的下载链接。**"""


def _scrub(text: str, *secrets: str) -> str:
    """把 URL 和已知凭据从错误信息里抹掉，再截断。"""
    cleaned = _URL_RE.sub("<url>", str(text))
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "<redacted>")
    return cleaned[:200]


class ReviewWorker:
    def __init__(
        self,
        *,
        workflow,
        cache,
        gp_packer_client,
        callback_base_url: str,
        report_secret: str,
        registry: ReportRegistry,
        artifact_type: str = "aab",
        desktop_factory: Callable[[str, str], Any] | None = None,
    ) -> None:
        self._workflow = workflow
        self._cache = cache
        self._gp_packer = gp_packer_client
        self._callback_base = (callback_base_url or "").rstrip("/")
        self._secret = report_secret or ""
        self._registry = registry
        self._artifact_type = artifact_type
        self._desktop_factory = desktop_factory or self._default_desktop
        self._lock = asyncio.Lock()

    @staticmethod
    def _default_desktop(share_url: str, password: str):
        from src.review.remote_desktop import RemoteDesktop

        return RemoteDesktop(share_url, password)

    # ---------- 领取 ----------

    def _pick_task(self) -> ReviewTask | None:
        store = self._workflow.store
        tasks = store.list_review_tasks()
        started_projects: set[str] = set()
        fresh: list[ReviewTask] = []
        for task in tasks:
            has_steps = bool(store.list_review_steps(task.task_id))
            if has_steps:
                started_projects.add(task.project_id)
            elif task.status == "waiting_human":
                fresh.append(task)
        candidates = [t for t in fresh if t.project_id not in started_projects]
        if not candidates:
            return None
        candidates.sort(key=lambda t: t.created_at)
        return candidates[0]

    # ---------- 主流程 ----------

    async def run_once(self) -> bool:
        """跑一个任务。返回 True 表示这轮确实处理了任务。"""
        if self._lock.locked():
            log.info("review-worker: 上一轮还没跑完，跳过")
            return False
        async with self._lock:
            task = self._pick_task()
            if task is None:
                return False
            log.info("review-worker: 领取任务 %s（项目 %s）", task.task_id, task.project_id)
            await self._run_task(task)
            return True

    async def _run_task(self, task: ReviewTask) -> None:
        task_id = task.task_id
        steps = self._workflow.plan_steps(task_id, list(STEP_KEYS), ACTOR)
        by_key = {step.step_key: step for step in steps}

        try:
            self._workflow.transition_task(task_id, "running", ACTOR)
        except Exception as exc:  # noqa: BLE001
            log.warning("review-worker: 任务 %s 进不了 running：%s", task_id, _scrub(str(exc)))
            return

        current: ReviewStep | None = None
        # 错误信息里要抹掉的凭据：访问密码、带签名的下载链接。
        scrub: list[str] = []
        try:
            current = self._begin(by_key, "resolve_inputs")
            access, link = await self._resolve_inputs(task)
            scrub.append(access.password)
            scrub.append(str(link.get("url") or ""))
            self._finish(current, "succeeded")
            current = None

            current = self._begin(by_key, "open_remote_desktop")
            desktop = self._desktop_factory(access.url, access.password)
            async with desktop:
                await desktop.open()
                self._finish(current, "succeeded")
                current = None

                current = self._begin(by_key, "download_aab_on_vps")
                await self._ensure_clean_input(desktop, task_id, access.password)
                payload = await self._download_and_report(desktop, task_id, link, access.password)
                self._finish(current, "succeeded")
                current = None

                current = self._begin(by_key, "verify_sha256")
                self._verify(payload, link)
                self._finish(current, "succeeded")
                current = None
        except Exception as exc:  # noqa: BLE001
            message = _scrub(str(exc), *scrub)
            log.warning("review-worker: 任务 %s 失败：%s", task_id, message)
            if current is not None:
                self._finish(current, "failed", error=message)
            try:
                self._workflow.transition_task(task_id, "failed", ACTOR, error=message)
            except Exception:  # noqa: BLE001
                log.exception("review-worker: 任务 %s 落不到 failed", task_id)
            return

        # 上传保持人工：把上传步骤挂成 blocked_human，任务回 waiting_human 等人。
        upload = by_key.get(UPLOAD_STEP_KEY)
        if upload is not None:
            self._advance(upload, "ready")
            self._advance(upload, "blocked_human")
        try:
            self._workflow.transition_task(task_id, "waiting_human", ACTOR)
        except Exception:  # noqa: BLE001
            log.exception("review-worker: 任务 %s 回不到 waiting_human", task_id)
        log.info("review-worker: 任务 %s 已下载并校验，等人工上传", task_id)

    # ---------- 步骤状态 ----------

    def _step(self, step: ReviewStep, status: str, error: str | None = None) -> ReviewStep:
        return self._workflow.update_step(step.step_id, status, ACTOR, error=error)

    def _advance(self, step: ReviewStep, status: str, error: str | None = None) -> ReviewStep:
        return self._step(step, status, error=error)

    def _begin(self, by_key: dict[str, ReviewStep], key: str) -> ReviewStep:
        """pending → ready → running，返回 running 状态的步骤。"""
        step = by_key[key]
        if step.status == "pending":
            step = self._advance(step, "ready")
        if step.status == "ready":
            step = self._advance(step, "running")
        by_key[key] = step
        return step

    def _finish(self, step: ReviewStep, status: str, error: str | None = None) -> ReviewStep:
        return self._advance(step, status, error=error)

    # ---------- 输入解析 ----------

    async def _resolve_inputs(self, task: ReviewTask):
        """从项目快照拿 vps_info 原值，从 gp-packer 拿带签名的下载链接。

        先查回传前置条件：没配好就别去唤醒 VPS——白开一次远程桌面还得等它睡着。
        """
        if not self._callback_base:
            raise WorkerError("回调 base URL 没配置")
        if not self._secret:
            raise WorkerError("回执令牌密钥没配置")

        from src.web.vps_info import VpsInfoError, parse_vps_info

        project = self._cache.get(task.project_id)
        if project is None:
            raise WorkerError("项目不在当前快照里")
        fields = [
            field
            for sheet in project.sheets
            for field in sheet.fields
            if field.recognized_as == "vps_info" and str(field.value or "").strip()
        ]
        if len(fields) != 1:
            raise WorkerError("项目必须恰好有一个配置好的 VPS")
        try:
            access = parse_vps_info(fields[0].value)
        except VpsInfoError as exc:
            raise WorkerError(f"vps_info 不可用：{exc}") from exc

        if self._gp_packer is None:
            raise WorkerError("gp-packer 没配置，拿不到下载链接")
        link = await self._gp_packer.get_public_link(task.project_id, type_=self._artifact_type)
        for key in ("url", "filename", "size", "sha256"):
            if not link.get(key):
                raise WorkerError(f"下载链接缺少 {key}")
        return access, link

    # ---------- 输入通道自检 ----------

    def _callback_url(self, kind: str, task_id: str) -> str:
        if not self._callback_base:
            raise WorkerError("回调 base URL 没配置")
        return f"{self._callback_base}/api/review/vps-{kind}/{task_id}"

    def _canary_command(self, token: str, task_id: str) -> str:
        return (
            "curl.exe -sS -o NUL -X POST "
            f"-H 'X-Vps-Report-Token: {token}' "
            f"'{self._callback_url('canary', task_id)}'"
        )

    async def _ensure_clean_input(self, desktop, task_id: str, password: str) -> None:
        """敲一条只带令牌的 curl，确认命令原样到了 VPS；不通就切一次输入法再试。"""
        # 先把 PowerShell 控制台开出来并拿到焦点，否则敲的字符根本没人接：
        # 命令没进控制台，回执自然永远不来（2026-12-08 线上首次实跑就栽在这）。
        await self._focus_console(desktop)
        for attempt in range(3):
            try:
                token = mint_token(self._secret, task_id, KIND_CANARY)
            except TokenError as exc:
                raise WorkerError(str(exc)) from exc
            self._registry.expect(task_id, KIND_CANARY)
            await desktop.type_command(self._canary_command(token, task_id))
            await desktop.press("Enter")
            got = await self._registry.wait(task_id, KIND_CANARY, CANARY_TIMEOUT)
            self._registry.forget(task_id, KIND_CANARY)
            if got is not None:
                log.info("review-worker: 输入通道自检通过（第 %d 次）", attempt + 1)
                return
            if attempt < 2:
                # Ctrl+Space 是双向开关：三次尝试覆盖「开」和「关」两种状态。
                await desktop.press("Control+Space")
                await asyncio.sleep(1.5)
        raise WorkerError("输入通道自检失败：canary 回执一直没到")

    async def _focus_console(self, desktop) -> None:
        """保证 PowerShell 控制台开着且有焦点，然后清掉上一轮留下的半行。"""
        try:
            await focus_console(desktop)
        except ConsoleError as exc:
            raise WorkerError(_scrub(str(exc))) from exc

    # ---------- 下载 + 回传 ----------

    def _download_command(self, *, url: str, filename: str, token: str, task_id: str) -> str:
        target = f"C:\\aab\\{filename}"
        callback = self._callback_url("report", task_id)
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

    async def _download_and_report(self, desktop, task_id: str, link: dict, password: str):
        try:
            token = mint_token(self._secret, task_id, KIND_REPORT)
        except TokenError as exc:
            raise WorkerError(str(exc)) from exc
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
            raise WorkerError("下载结果回执超时")
        # 下载失败要算在下载这一步头上，不能拖到校验那步才发现。
        if payload.get("error"):
            raise WorkerError(f"VPS 报告失败：{payload['error']}")
        return payload

    def _verify(self, payload: dict, link: dict) -> None:
        if payload.get("error"):
            raise WorkerError(f"VPS 报告失败：{payload['error']}")
        sha = str(payload.get("sha256") or "")
        if not _SHA256_RE.match(sha):
            raise WorkerError("回执里的 sha256 格式不对")
        try:
            size = int(payload.get("size"))
        except (TypeError, ValueError):
            raise WorkerError("回执里的 size 不是整数") from None
        expected_size = int(link["size"])
        if size != expected_size:
            raise WorkerError(f"文件大小不符：{size} != {expected_size}")
        expected_sha = str(link["sha256"]).upper()
        if sha.upper() != expected_sha:
            raise WorkerError("SHA256 与后台权威值不符")
