"""VPS 结果回传：一次性令牌 + 进程内回执登记。

VPS 上的 PowerShell 用 `curl.exe` 把两类东西 POST 回后台：

- ``canary``：只用来确认「敲进去的命令真的原样到了 VPS」——绕开输入法状态的不确定性
- ``report``：下载完成后的文件大小与 SHA256（或失败原因）

这两条回调来自项目 VPS，没有浏览器登录态，所以不能用 review session；改用一次性
HMAC 令牌：

- 令牌 = ``<issued_at>.<base64url(HMAC-SHA256(secret, "task_id|kind|issued_at"))>``
- 校验：签名对得上 + 没过期；**同一枚令牌只能用一次**（内存里记已消费的令牌）
- 令牌只出现在 VPS 的命令行里（一次性、绑定单个任务），**绝不进日志、审计、响应体**

回执登记是进程内的：worker 和 FastAPI 跑在同一个事件循环里，路由处理函数收到回调时
:meth:`ReportRegistry.deliver`，worker 用 ``await registry.wait(...)`` 等它。
这样「命令有没有真的执行」不需要读屏、不需要 OCR。
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import time
from typing import Any

KIND_CANARY = "canary"
KIND_REPORT = "report"
# 输入法前置检查（2026-12-11）：检查与移除各用一枚令牌、各走一条路由。
# 分开是为了不让上一轮迟到的回执被下一轮当成自己的结果。
KIND_IME_CHECK = "ime-check"
KIND_IME_REMOVE = "ime-remove"
KINDS = (KIND_CANARY, KIND_REPORT, KIND_IME_CHECK, KIND_IME_REMOVE)

# 令牌寿命：AAB 下载走代理要 1–2 分钟，留足余量；过期后只能人工重跑。
DEFAULT_TTL_SECONDS = 1800
# 时钟偏差容忍（VPS 与服务器不同步时别把刚签发的令牌判成"来自未来"）。
CLOCK_SKEW_SECONDS = 120
# 已消费令牌的上限：防内存无限增长。超出后按先进先出淘汰。
MAX_CONSUMED_TOKENS = 512
# 到达计数（诊断用）的上限：同样先进先出淘汰，别让内存无限增长。
MAX_TRACKED_ARRIVALS = 256


class TokenError(Exception):
    """令牌不可用。**对外只回一句通用文案**，不要把具体原因回给调用方。"""


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _sign(secret: str, task_id: str, kind: str, issued: int) -> str:
    payload = f"{task_id}|{kind}|{issued}".encode("utf-8")
    return _b64(hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).digest())


def mint_token(secret: str, task_id: str, kind: str, *, now: float | None = None) -> str:
    """签发一枚绑定 (task_id, kind) 的一次性令牌。"""
    if not secret:
        raise TokenError("vps report secret is not configured")
    if kind not in KINDS:
        raise TokenError(f"unknown kind: {kind}")
    issued = int(now if now is not None else time.time())
    return f"{issued}.{_sign(secret, task_id, kind, issued)}"


def verify_token(
    secret: str,
    task_id: str,
    kind: str,
    token: str,
    *,
    now: float | None = None,
    ttl: int = DEFAULT_TTL_SECONDS,
) -> None:
    """签名或有效期不对就抛 :class:`TokenError`。**不检查是否已用过**（那是 registry 的事）。"""
    if not secret or not isinstance(token, str) or "." not in token:
        raise TokenError("malformed token")
    issued_raw, _, signature = token.partition(".")
    if not issued_raw.isdigit() or not signature:
        raise TokenError("malformed token")
    issued = int(issued_raw)
    if not hmac.compare_digest(_sign(secret, task_id, kind, issued), signature):
        raise TokenError("signature mismatch")
    current = now if now is not None else time.time()
    if current < issued - CLOCK_SKEW_SECONDS:
        raise TokenError("token issued in the future")
    if current - issued > ttl:
        raise TokenError("token expired")


class ReportRegistry:
    """进程内的回执登记处：worker 等、路由投递。

    单进程单事件循环；多进程部署（uvicorn workers > 1）不支持——本项目是单线程 uvicorn。
    """

    def __init__(self) -> None:
        self._events: dict[tuple[str, str], asyncio.Event] = {}
        self._payloads: dict[tuple[str, str], dict[str, Any]] = {}
        self._consumed: list[str] = []
        self._consumed_set: set[str] = set()
        self._arrivals: dict[tuple[str, str], dict[str, int]] = {}
        self._arrivals_order: list[tuple[str, str]] = []

    # ---------- 到达计数（只用于诊断，不参与鉴权） ----------

    def reset_arrivals(self, task_id: str, kind: str) -> None:
        """一轮自检开始前清零。"""
        self._arrivals.pop((task_id, kind), None)

    def note_arrival(self, task_id: str, kind: str, *, accepted: bool) -> None:
        """记一次回调到达——**不管令牌过没过**。

        有了它，worker 才能把「服务端一次都没收到（命令没敲进去 / curl 没发出去）」和
        「服务端收到了但被拒（令牌或任务对不上）」分开报，而不是笼统一句「回执没到」。
        """
        key = (task_id, kind)
        stats = self._arrivals.get(key)
        if stats is None:
            if len(self._arrivals_order) >= MAX_TRACKED_ARRIVALS:
                self._arrivals.pop(self._arrivals_order.pop(0), None)
            stats = {"total": 0, "accepted": 0, "rejected": 0}
            self._arrivals[key] = stats
            self._arrivals_order.append(key)
        stats["total"] += 1
        stats["accepted" if accepted else "rejected"] += 1

    def arrivals(self, task_id: str, kind: str) -> dict[str, int]:
        """这一轮到目前为止服务端收到过几次（total / accepted / rejected）。"""
        return dict(self._arrivals.get(
            (task_id, kind), {"total": 0, "accepted": 0, "rejected": 0}))

    # ---------- 令牌单次使用 ----------

    def consume(self, token: str) -> bool:
        """令牌第一次出现返回 True；重复出现返回 False（防重放）。"""
        if token in self._consumed_set:
            return False
        self._consumed_set.add(token)
        self._consumed.append(token)
        if len(self._consumed) > MAX_CONSUMED_TOKENS:
            oldest = self._consumed.pop(0)
            self._consumed_set.discard(oldest)
        return True

    # ---------- 回执 ----------

    def expect(self, task_id: str, kind: str) -> None:
        """worker 在发命令前调用，声明「我在等这个回执」。

        如果回执已经先到了（投递早于 expect），事件直接置位，不会丢。
        """
        key = (task_id, kind)
        event = asyncio.Event()
        if key in self._payloads:
            event.set()
        self._events[key] = event

    def deliver(self, task_id: str, kind: str, payload: dict[str, Any]) -> None:
        """路由处理函数在令牌校验通过后调用。"""
        key = (task_id, kind)
        self._payloads[key] = payload
        event = self._events.get(key)
        if event is not None:
            event.set()

    async def wait(self, task_id: str, kind: str, timeout: float) -> dict[str, Any] | None:
        """等回执；超时返回 None（调用方自己决定怎么处置）。"""
        key = (task_id, kind)
        event = self._events.get(key)
        if event is None:
            return None
        try:
            await asyncio.wait_for(event.wait(), timeout=timeout)
        except (asyncio.TimeoutError, TimeoutError):
            return None
        return self._payloads.get(key)

    def forget(self, task_id: str, kind: str) -> None:
        """一轮结束后清掉，免得下一轮读到上一轮回执。"""
        key = (task_id, kind)
        self._events.pop(key, None)
        self._payloads.pop(key, None)

    def reset(self) -> None:
        self._events.clear()
        self._payloads.clear()
        self._consumed.clear()
        self._consumed_set.clear()
        self._arrivals.clear()
        self._arrivals_order.clear()
