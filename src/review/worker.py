"""提审自动化 worker：串行领取任务，在项目 VPS 上下载 AAB 并校验，然后停下等人工上传。

边界（2026-12-08 用户拍板）：

- 自动化到 ``verify_sha256`` 为止。Play Console 上传**保持人工**：步骤置 ``blocked_human``，
  任务回 ``waiting_human``。全程不碰 Google 账号、密码、MFA、cookie。
- **串行**：一次只跑一个任务（APScheduler ``max_instances=1`` + 进程内锁双保险）。
- 领取条件：任务 ``waiting_human`` 且**还没有任何步骤**，并且同项目**没有任务正在跑**。
  后一条是为了防「重复点创建任务」把同一台 VPS 并发跑好几遍；已经跑完（停在
  ``waiting_human`` 等人工上传）或失败的历史任务不挡路，否则一个项目跑过一次就再也
  建不了新任务。创建侧同时做了幂等（同项目已有排队任务就复用，不再堆一串）。
- 失败不重试：任务落到 ``failed``，要重来得人工新建任务——避免自动化在坏状态下反复折腾 VPS。
- 拿不到 AAB 下载链接时（gp-packer 404）不判失败：发起一次构建、等结果、拿到链接再继续
  （见 :mod:`src.review.build_flow`）。构建记录按任务存，**不会重复发起**。

VPS 侧怎么敲命令、怎么等回执在 :mod:`src.review.vps_ops`；步骤序列在 :mod:`src.review.steps`。
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any, Callable

from src.gp_packer_errors import GpPackerNotFound
from src.models.review import REVIEW_TASK_IN_FLIGHT_STATUSES, ReviewStep, ReviewTask
from src.review.build import BuildCoordinator
from src.review.build_flow import BuildFlow
from src.review.steps import BUILD_STEP_KEY, STEP_KEYS, UPLOAD_STEP_KEY
from src.review.vps_ops import VpsOps
from src.review.vps_report import ReportRegistry

log = logging.getLogger(__name__)

ACTOR = "review-worker"

_URL_RE = re.compile(r"https?://\S+")


class WorkerError(Exception):
    """worker 侧的失败。**消息里不许带分享链接、key、访问密码、带签名的下载链接。**"""


def _is_done(step: ReviewStep) -> bool:
    """步骤是否已经走完（成功或明确跳过）——重试时这些步骤不再重跑。"""
    return step.status in ("succeeded", "skipped")


def _scrub(text: str, *secrets: str) -> str:
    """把 URL 和已知凭据从错误信息里抹掉，再截断。"""
    cleaned = _URL_RE.sub("<url>", str(text))
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "<redacted>")
    return cleaned[:200]


def _ime_text(langs: object, tips: object) -> str | None:
    """输入法审计里的一侧：语言列表 + 输入法 TIP，写成 ``langs=…|tips=…``。"""
    parts = []
    if langs:
        parts.append(f"langs={langs}")
    if tips:
        parts.append(f"tips={tips}")
    return "|".join(parts)[:200] or None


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
        builds: BuildCoordinator | None = None,
        retries=None,
        machines=None,
        artifact_type: str = "aab",
        desktop_factory: Callable[[str, str], Any] | None = None,
        on_start_review: Callable[[str], Any] | None = None,
    ) -> None:
        self._workflow = workflow
        self._cache = cache
        self._gp_packer = gp_packer_client
        self._callback_base = (callback_base_url or "").rstrip("/")
        self._secret = report_secret or ""
        self._artifact_type = artifact_type
        self._desktop_factory = desktop_factory or self._default_desktop
        # 「用户点了重试」的请求记录；None = 没接，重试功能不可用（失败任务不会被自动重试）。
        self._retries = retries
        # VPS 机器表；None = 没接，退回读表格里的 vps_info 列。
        self._machines = machines
        # 「开始提审」的钩子：把项目状态写回表格（写「复审中」）。失败不连累任务。
        self._on_start_review = on_start_review
        self._lock = asyncio.Lock()
        self._vps = VpsOps(
            registry=registry, secret=report_secret, callback_base=callback_base_url
        )
        self._build_flow = (
            BuildFlow(
                workflow=workflow,
                coordinator=builds,
                resolve_access=self._resolve_access,
                drive=self._drive_download,
                park=self._park_for_human,
                scrub=_scrub,
            )
            if builds is not None
            else None
        )

    @staticmethod
    def _default_desktop(share_url: str, password: str):
        from src.review.remote_desktop import RemoteDesktop

        return RemoteDesktop(share_url, password)

    # ---------- 领取 ----------

    def _pick_task(self) -> ReviewTask | None:
        """挑一条要跑的任务：新建排队的，或用户点了「重试」的。

        - 新建排队：``waiting_human`` 且零步骤；
        - 重试：任务状态仍是 ``failed``，但 ``review_retry`` 里有它的重试请求。

        两种都要求同项目**没有别的任务正在跑**（按
        :data:`REVIEW_TASK_IN_FLIGHT_STATUSES` 判：running / awaiting_build /
        awaiting_approval / preparing）。历史任务（已停在 waiting_human 等人工上传、
        或 failed / cancelled）**不挡路** —— 否则一个项目跑过一次之后就再也建不了新任务。
        防重复靠两头：创建时幂等（同项目已有排队任务就复用）+ 这里不让同项目并发跑。
        """
        store = self._workflow.store
        tasks = store.list_review_tasks()
        in_flight = {
            task.project_id
            for task in tasks
            if task.status in REVIEW_TASK_IN_FLIGHT_STATUSES
        }
        retry_ids = set(self._retries.list_pending()) if self._retries is not None else set()
        fresh = [
            task
            for task in tasks
            if task.status == "waiting_human" and not store.list_review_steps(task.task_id)
        ]
        retrying = [task for task in tasks if task.task_id in retry_ids and task.status == "failed"]
        candidates = [
            task
            for task in fresh + retrying
            # 自己不算「同项目别的任务在跑」——重试任务本身是 failed，不在 in_flight 里；
            # 但同一个项目若另有任务在跑，就先等它。
            if task.project_id not in in_flight
        ]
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
            # 先处理「在等构建结果」的任务（含回调已到、进程崩过等情形），再领新任务。
            if self._build_flow is not None and await self._build_flow.advance():
                return True
            task = self._pick_task()
            if task is None:
                return False
            is_retry = (
                self._retries is not None
                and task.status == "failed"
                and self._retries.get(task.task_id) is not None
            )
            if is_retry:
                # 请求只消费一次：先清掉再跑，失败也不会被反复重试。
                self._retries.clear(task.task_id)
                log.info("review-worker: 重试任务 %s（项目 %s）", task.task_id, task.project_id)
                await self._resume_task(task)
                return True
            log.info("review-worker: 领取任务 %s（项目 %s）", task.task_id, task.project_id)
            # 领取即「开始提审」：把项目状态写回表格。放在 plan_steps 之前——
            # 万一进程在这之后崩了，任务还没有步骤，下一轮会被重新领取，状态也就补上了。
            await self._mark_review_started(task.project_id)
            await self._run_task(task)
            return True

    async def _mark_review_started(self, project_id: str) -> None:
        """触发「开始提审」的状态写回。**任何失败都只记日志，不让任务失败。**"""
        if self._on_start_review is None:
            return
        try:
            await self._on_start_review(project_id)
        except Exception:  # noqa: BLE001
            log.exception("review-worker: 开始提审的状态写回失败（project=%s）", project_id)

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
        try:
            current = self._begin(by_key, "resolve_inputs")
            access, link = await self._resolve_inputs(task)
            self._finish(current, "succeeded")
            current = None

            if link is None:
                # 没有 AAB：发起一次构建并挂起，拿到结果后由 build_flow 续跑。
                if self._build_flow is None:
                    raise WorkerError("拿不到 AAB 下载链接，且没有配置构建流程")
                await self._build_flow.start(task, by_key)
                return
            self._skip_build_step(by_key)
            await self._drive_download(task_id, by_key, access, link)
        except Exception as exc:  # noqa: BLE001
            message = _scrub(str(exc))
            log.warning("review-worker: 任务 %s 失败：%s", task_id, message)
            if current is not None:
                self._finish(current, "failed", error=message)
            self._fail_task(task_id, message)
            return

        self._park_for_human(task_id, by_key)

    async def _resume_task(self, task: ReviewTask) -> None:
        """用户点了「重试」：从失败那一步接着跑，**已完成的步骤不重跑**。

        与新建任务的关键差别：步骤已经存在（状态各异），所以每一段都先看自己要不要跑；
        ``resolve_inputs`` 只需重新解析 VPS 信息（读项目表，无副作用），下载链接按需现取。
        """
        task_id = task.task_id
        steps = self._workflow.plan_steps(task_id, list(STEP_KEYS), ACTOR)
        by_key = {step.step_key: step for step in steps}

        try:
            self._workflow.transition_task(task_id, "running", ACTOR)
        except Exception as exc:  # noqa: BLE001
            log.warning("review-worker: 重试任务 %s 进不了 running：%s", task_id, _scrub(str(exc)))
            return

        current: ReviewStep | None = None
        try:
            access = self._resolve_access(task)
            link: dict | None = None
            if not _is_done(by_key["resolve_inputs"]):
                current = self._begin(by_key, "resolve_inputs")
                access, link = await self._resolve_inputs(task)
                self._finish(current, "succeeded")
                current = None
            elif self._needs_link(by_key):
                # 后续步骤要用权威链接：现取（拿不到 = 现在还是没有 AAB → 走构建）。
                link = await self._fetch_link(task)

            if not _is_done(by_key[BUILD_STEP_KEY]):
                if link is None:
                    if self._build_flow is None:
                        raise WorkerError("拿不到 AAB 下载链接，且没有配置构建流程")
                    current = self._begin(by_key, BUILD_STEP_KEY)
                    current = None
                    await self._build_flow.start(task, by_key, retry=True)
                    return
                self._skip_build_step(by_key)

            await self._drive_download(task_id, by_key, access, link or {})
        except Exception as exc:  # noqa: BLE001
            message = _scrub(str(exc))
            log.warning("review-worker: 重试任务 %s 失败：%s", task_id, message)
            if current is not None:
                self._finish(current, "failed", error=message)
            self._fail_task(task_id, message)
            return

        self._park_for_human(task_id, by_key)

    @staticmethod
    def _needs_link(by_key: dict[str, ReviewStep]) -> bool:
        """下载/校验这几步里还有没完成的 → 需要权威下载链接。"""
        return any(
            not _is_done(by_key[key])
            for key in ("open_remote_desktop", "download_aab_on_vps", "verify_sha256")
        )

    async def _fetch_link(self, task: ReviewTask) -> dict | None:
        """现取 gp-packer 的权威下载链接；404（没有 AAB）返回 None。"""
        if self._gp_packer is None:
            raise WorkerError("gp-packer 没配置，拿不到下载链接")
        try:
            link = await self._gp_packer.get_public_link(
                task.project_id, type_=self._artifact_type
            )
        except GpPackerNotFound:
            return None
        for key in ("url", "filename", "size", "sha256"):
            if not link.get(key):
                raise WorkerError(f"下载链接缺少 {key}")
        return link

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

    def _skip_build_step(self, by_key: dict[str, ReviewStep]) -> None:
        """已有下载链接：构建这步不适用，直接 skipped。"""
        step = by_key.get(BUILD_STEP_KEY)
        if step is not None and step.status == "pending":
            by_key[BUILD_STEP_KEY] = self._advance(step, "skipped")

    def _fail_task(self, task_id: str, message: str) -> None:
        try:
            self._workflow.transition_task(task_id, "failed", ACTOR, error=message)
        except Exception:  # noqa: BLE001
            log.exception("review-worker: 任务 %s 落不到 failed", task_id)

    def _park_for_human(self, task_id: str, by_key: dict[str, ReviewStep]) -> None:
        """上传保持人工：把上传步骤挂成 blocked_human，任务回 waiting_human 等人。"""
        upload = by_key.get(UPLOAD_STEP_KEY)
        if upload is not None:
            self._advance(upload, "ready")
            self._advance(upload, "blocked_human")
        try:
            self._workflow.transition_task(task_id, "waiting_human", ACTOR)
        except Exception:  # noqa: BLE001
            log.exception("review-worker: 任务 %s 回不到 waiting_human", task_id)
        log.info("review-worker: 任务 %s 已下载并校验，等人工上传", task_id)

    # ---------- 输入解析 ----------

    async def _resolve_inputs(self, task: ReviewTask):
        """从项目快照拿 vps_info 原值，从 gp-packer 拿带签名的下载链接。

        先查回传前置条件：没配好就别去唤醒 VPS——白开一次远程桌面还得等它睡着。
        返回 ``(access, link)``；``link`` 为 None 表示对方没有这个类型的构建，
        需要先发起构建（见 :mod:`src.review.build_flow`）。
        """
        if not self._callback_base:
            raise WorkerError("回调 base URL 没配置")
        if not self._secret:
            raise WorkerError("回执令牌密钥没配置")

        access = self._resolve_access(task)

        if self._gp_packer is None:
            raise WorkerError("gp-packer 没配置，拿不到下载链接")
        try:
            link = await self._gp_packer.get_public_link(
                task.project_id, type_=self._artifact_type
            )
        except GpPackerNotFound:
            # 404 = 该 appid 没有这个类型的构建（或被隐藏前缀过滤）→ 走构建。
            return access, None
        for key in ("url", "filename", "size", "sha256"):
            if not link.get(key):
                raise WorkerError(f"下载链接缺少 {key}")
        return access, link

    def _resolve_access(self, task: ReviewTask):
        """拿到这个任务要用的 VPS 访问信息。

        机器表是唯一来源：任务上的 ``vps_id`` 就是机器编号。旧任务（机器表上线前建的）
        的 vps_id 是「表格那一格」的派生 id，退回读表格，保证历史任务还能重试。
        """
        from src.web.vps_info import (
            VpsAccess,
            VpsInfoError,
            access_password_problem,
            parse_vps_info,
        )

        machine = self._machines.get(task.vps_id) if self._machines is not None else None
        if machine is not None and machine["enabled"] and not machine["deleted"]:
            # 分享链接明确过期就别去唤醒 VPS（建任务时已经拦过一次，重试/续跑同样要拦）。
            from src.web.vps_expiry import is_expired

            if is_expired(machine.get("expires_at")):
                raise WorkerError("机器的分享链接已过期，请到 VPS 管理里更新链接")
            password = machine["password"]
            problem = access_password_problem(password)
            if problem:
                # 别去唤醒 VPS：密码不对时面板不会给出桌面，白等两分钟才报错。
                raise WorkerError(
                    f"机器 {task.vps_id} 的访问密码字段不可用：{problem}。"
                    "请到 VPS 管理里把访问密码改成只填密码本身"
                )
            return VpsAccess(url=machine["share_url"], password=password)

        project = self._cache.get(task.project_id)
        if project is None:
            raise WorkerError("项目不在当前快照里")
        fields = [
            field
            for sheet in project.sheets
            for field in sheet.fields
            if field.recognized_as == "vps_info" and str(field.value or "").strip()
        ]
        # 走到这里说明没法用机器表：要么 vps_id 是机器表上线前的旧编号，要么机器已停用/删除。
        # 两种都只能退回读表格那一格——而那格现在可能已经被清空/改写，重试必然失败。
        if machine is not None:
            legacy = f"机器 {task.vps_id} 已停用或已删除，不能用；"
        else:
            legacy = (
                f"这个任务的 vps_id「{task.vps_id}」是机器表上线前的旧编号，机器表里没有它，"
                "只能退回读表格里的 VPS 那一格；"
            )
        advice = "请在项目详情页重新建任务（会走机器表里绑定的机器）"
        if len(fields) != 1:
            raise WorkerError(f"{legacy}表格里那一格现在是空的或不唯一。{advice}")
        try:
            return parse_vps_info(fields[0].value)
        except VpsInfoError as exc:
            raise WorkerError(f"{legacy}表格里那一格已不可用（{exc}）。{advice}") from exc

    # ---------- 下载 + 校验 ----------

    async def _drive_download(
        self, task_id: str, by_key: dict[str, ReviewStep], access, link: dict
    ) -> None:
        """开远程桌面 → 下载 AAB → 校验；失败时把当前步骤落 failed 再抛。

        重试时可能只差最后几步：已 ``succeeded`` / ``skipped`` 的阶段不再重跑，
        也不改它们的状态（步骤终点态不能回退）。远程桌面会话仍然要重新开一个——
        上一次的会话早就随进程/上下文结束了，没有它没法在 VPS 上敲命令。
        """
        need_open = not _is_done(by_key["open_remote_desktop"])
        need_download = not _is_done(by_key["download_aab_on_vps"])
        need_verify = not _is_done(by_key["verify_sha256"])
        if not (need_open or need_download or need_verify):
            return

        current: ReviewStep | None = None
        try:
            desktop = self._desktop_factory(access.url, access.password)
            async with desktop:
                # 先把步骤挂成 running 再去开桌面：打开失败时原因会落在这一步上，
                # 页面不会停在一个 pending 步骤上显示「等待开始」
                # （2026-12-13 MZ-M60010 / VPS-009 就是那样，任务 failed 却显示已完成 1/7）。
                if need_open:
                    current = self._begin(by_key, "open_remote_desktop")
                await desktop.open()
                if need_open:
                    self._finish(current, "succeeded")
                    current = None

                payload = None
                if need_download or need_verify:
                    # 校验要拿 VPS 回传的 size/sha256：下载步骤虽然已经成功过，
                    # 也得让 VPS 再下载一次（步骤状态保持不变，只是不再重标记）。
                    if need_download:
                        current = self._begin(by_key, "download_aab_on_vps")
                    await self._preflight(desktop, task_id)
                    payload = await self._vps.download_and_report(desktop, task_id, link)
                    if current is not None:
                        self._finish(current, "succeeded")
                        current = None

                if need_verify:
                    current = self._begin(by_key, "verify_sha256")
                    self._vps.verify(payload, link)
                    self._finish(current, "succeeded")
                    current = None
        except Exception as exc:  # noqa: BLE001
            message = _scrub(str(exc), access.password, str(link.get("url") or ""))
            log.warning("review-worker: 任务 %s 下载校验失败：%s", task_id, message)
            if current is not None:
                self._finish(current, "failed", error=message)
            raise WorkerError(message) from exc

    def _audit_ime(self, task_id: str, ime: dict) -> None:
        """把输入法检查/移除的结论写进审计（只追加）。写不进去只记 WARNING，不连累任务。"""
        try:
            from datetime import datetime, timezone
            from uuid import uuid4

            from src.models.review import ReviewAudit

            store = self._workflow.store
            now = datetime.now(timezone.utc)
            changed = bool(ime.get("changed"))
            store.append_review_audit(ReviewAudit(
                str(uuid4()), task_id, ACTOR,
                "ime_removed" if changed else "ime_check_clean",
                now,
                before=_ime_text(ime.get("before"), ime.get("before_tips")),
                after=_ime_text(ime.get("langs"), ime.get("tips")),
            ))
        except Exception:  # noqa: BLE001
            log.warning("review-worker: 输入法结论写审计失败（task=%s）", task_id, exc_info=True)

    async def _preflight(self, desktop, task_id: str) -> None:
        """敲业务命令之前的固定前置（2026-12-11 拍板；2026-12-14 调整顺序）。

        1. **先**做输入通道自检（短命令 + 恢复动作兜底）——确认这台机器现在敲得进命令；
        2. 再查输入法：有中文就移除、只留英文，没有就什么都不改；
        3. 动过输入法就**再自检一次**（语言列表变了，输入法开关状态可能跟着翻）。

        输入法检查必须排在自检之后：它是最长、Shift 字符最多的一条命令，放在输入法状态
        未知的机器上第一个敲，最容易被吞成语法错误——2026-12-13 的 VPS-008 与 VPS-027
        就是这样，三次尝试服务端 0 次请求，任务直接失败。
        """
        try:
            await self._vps.ensure_clean_input(desktop, task_id)
            ime = await self._vps.ensure_english_ime(desktop, task_id)
            self._audit_ime(task_id, ime)
            if ime.get("changed"):
                await self._vps.ensure_clean_input(desktop, task_id)
        except Exception as exc:  # noqa: BLE001
            self._audit_preflight_failure(task_id, exc)
            raise

    def _audit_preflight_failure(self, task_id: str, exc: Exception) -> None:
        """前置步骤失败也要留痕：任务落 failed 之后，还能从审计里看出卡在哪、报了什么。"""
        try:
            from datetime import datetime, timezone
            from uuid import uuid4

            from src.models.review import ReviewAudit

            self._workflow.store.append_review_audit(ReviewAudit(
                str(uuid4()), task_id, ACTOR, "preflight_failed",
                datetime.now(timezone.utc),
                error=_scrub(str(exc))[:200] or None,
            ))
        except Exception:  # noqa: BLE001
            log.warning("review-worker: 前置失败写审计失败（task=%s）", task_id, exc_info=True)
