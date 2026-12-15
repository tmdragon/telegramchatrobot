"""gp-packer-server 构建相关 API。

- ``POST /api/v1/builds``：发起一次构建（需 **builds** 授权；同一 appid 已有构建在跑 → 409）
- ``GET /api/v1/builds/<id>``：查单个构建状态（``?tail=N`` 附带日志尾部）
- ``GET /api/v1/builds/``：列出构建（按授权过滤，最新在前）

单独成模块（理由同 src/store/review_build.py）：gp_packer.py 已经有 380 行，
构建这条链路自己带 429 退避与 409 语义，不适合塞进通用 GET 客户端里。

限流：每 token 每分钟 60 次（按 Authorization 头计）。429 一律退避重试，
最多 ``RATE_LIMIT_RETRIES`` 次；仍超限就抛 GpPackerRateLimited，由调用方决定是
「下轮再试」还是「判失败」——**不许硬刚**。
"""
from __future__ import annotations

import asyncio
from typing import Any, Optional

import httpx

from src.gp_packer_errors import (
    GpPackerAuthError,
    GpPackerConflict,
    GpPackerError,
    GpPackerNotFound,
    GpPackerRateLimited,
)

# 构建终态（对方文档：succeeded / failed / canceled）。
BUILD_TERMINAL_STATUSES = frozenset({"succeeded", "failed", "canceled"})

RATE_LIMIT_RETRIES = 3
RATE_LIMIT_BACKOFF_SECONDS = 2.0


class BuildsMixin:
    """混进 GpPackerClient；依赖它的 base_url / token / timeout / _headers()。"""

    # 退避基数，测试里会改成 0 以免真睡。
    rate_limit_backoff: float = RATE_LIMIT_BACKOFF_SECONDS

    async def _build_request(
        self, method: str, path: str, *, json_body: Optional[dict] = None
    ) -> Any:
        url = f"{self.base_url}{path}"
        headers = self._headers()
        last: Optional[httpx.Response] = None
        for attempt in range(RATE_LIMIT_RETRIES):
            try:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    response = await client.request(
                        method, url, headers=headers, json=json_body
                    )
            except httpx.RequestError as exc:
                raise GpPackerError(
                    f"request failed: {type(exc).__name__}: {exc}"
                ) from exc
            last = response
            if response.status_code != 429:
                return self._build_result(response)
            if attempt < RATE_LIMIT_RETRIES - 1:
                await asyncio.sleep(self.rate_limit_backoff * (2**attempt))
        raise GpPackerRateLimited("rate limit exceeded", status=429, detail=_detail(last))

    @staticmethod
    def _build_result(response: httpx.Response) -> Any:
        status = response.status_code
        detail = _detail(response)
        if status in (200, 201):
            try:
                return response.json()
            except ValueError as exc:
                raise GpPackerError("build response is not JSON", status=status) from exc
        if status == 409:
            raise GpPackerConflict(detail or "build already running", status=409, detail=detail)
        if status == 404:
            raise GpPackerNotFound(detail or "not found", status=404, detail=detail)
        if status in (401, 403):
            raise GpPackerAuthError(detail or "auth failed", status=status, detail=detail)
        if status == 410:
            raise GpPackerAuthError("token expired", status=410, detail=detail)
        raise GpPackerError(f"HTTP {status}", status=status, detail=detail)

    # ---------- 构建 ----------

    async def create_build(
        self, appid: str, *, build_type: str = "aab", callback_url: Optional[str] = None
    ) -> dict:
        """发起一次构建。201 返回构建对象；409 表示该 appid 已有构建在跑。

        ``callback_url`` 必须是公网 HTTPS、443 端口——对方只投递一次、超时 5 秒、
        不转发我们的 Bearer token、不跟随重定向。
        """
        body: dict[str, Any] = {"appid": appid, "build_type": build_type}
        if callback_url:
            body["callback_url"] = callback_url
        payload = await self._build_request("POST", "/api/v1/builds", json_body=body)
        if not isinstance(payload, dict) or payload.get("id") is None:
            raise GpPackerError("build response has no id", status=201)
        return payload

    async def get_build(self, build_id: int, *, tail: int = 0) -> dict:
        """查单个构建状态。``tail>0`` 时附带最后 N 行日志。"""
        path = f"/api/v1/builds/{int(build_id)}"
        if tail > 0:
            path += f"?tail={int(tail)}"
        payload = await self._build_request("GET", path)
        if not isinstance(payload, dict):
            raise GpPackerError("build response is not a JSON object", status=200)
        return payload

    async def list_builds(self) -> list[dict]:
        """列出构建（最新在前）。响应形状文档没写死，dict / list 都收。"""
        payload = await self._build_request("GET", "/api/v1/builds/")
        if isinstance(payload, dict):
            items = payload.get("builds")
        else:
            items = payload
        if not isinstance(items, list):
            return []
        return [item for item in items if isinstance(item, dict)]


def _detail(response: Optional[httpx.Response]) -> Optional[str]:
    if response is None:
        return None
    try:
        data = response.json()
    except Exception:  # noqa: BLE001 —— 非 JSON 响应没有 detail 可言
        return None
    return data.get("detail") if isinstance(data, dict) else None


def build_status(payload: dict) -> str:
    """把构建状态归一成小写；缺失返回空串。"""
    return str(payload.get("status") or "").strip().lower()


def is_terminal(payload: dict) -> bool:
    return build_status(payload) in BUILD_TERMINAL_STATUSES
