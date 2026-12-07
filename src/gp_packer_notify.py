"""gp-packer-server 的「App ID 变更通知」发送端。

对方接口(《打包构建接口.md》 § POST /api/v1/notifications)：
    POST {base_url}/api/v1/notifications
    Authorization: Bearer <token>
    Content-Type: application/json
    {"appid": "...", "type": "created", "kvs": {...}, "message": "..."}

- 成功: 204 No Content(响应无 body)
- 400 请求体不合法 / 403 token 没有覆盖该 appid 的 notifications 授权 /
  413 请求体超过 64 KiB / 429 超过每 token 60 次/分钟

复用已有的 GpPackerClient(同一把 token / 同一个 base_url),不另造配置。
"""
from __future__ import annotations

import json
from typing import Any, Optional

import httpx

from src.gp_packer import GpPackerAuthError, GpPackerError, GpPackerRateLimited

NOTIFY_PATH = "/api/v1/notifications"
# 对方文档:body 超过 64 KiB 返回 413。留点余量,别撞线。
MAX_BODY_BYTES = 60 * 1024


def build_body(
    *,
    appid: str,
    type: str,
    kvs: Optional[dict] = None,
    message: str = "",
) -> dict:
    """构造请求体。kvs 只放变化的字段,没有就 {}。"""
    return {
        "appid": appid,
        "type": type,
        "kvs": dict(kvs or {}),
        "message": message or "",
    }


async def send_notification(
    client,
    *,
    appid: str,
    type: str,
    kvs: Optional[dict] = None,
    message: str = "",
    timeout: Optional[float] = None,
) -> int:
    """发一条通知,返回 HTTP 状态码(204 = 成功)。

    Args:
        client: GpPackerClient 实例(用它的 base_url / token / timeout);
                任何具备这三个属性的对象都行,方便测试替换。
        appid: 对方的 App ID。
        type: created / modified / deleted / 自定义小写名。
        kvs: 只放变化的字段;None = {}。
        message: 可选自由文本。
        timeout: 覆盖 client 的默认超时(秒)。

    Raises:
        GpPackerAuthError: 401/403/410 —— token 问题或没有 notifications 授权。
        GpPackerRateLimited: 429 —— 触发对方的限流。
        GpPackerError: 其它状态码 / 网络错误 / 请求体过大。
    """
    base_url = getattr(client, "base_url", "").rstrip("/")
    token = getattr(client, "token", "")
    if not base_url or not token:
        raise GpPackerError("gp-packer client is not configured")

    body = build_body(appid=appid, type=type, kvs=kvs, message=message)
    raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if len(raw) > MAX_BODY_BYTES:
        raise GpPackerError(f"request body too large: {len(raw)} bytes")

    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    url = f"{base_url}{NOTIFY_PATH}"
    t = timeout if timeout is not None else float(getattr(client, "timeout", 15.0))
    try:
        async with httpx.AsyncClient(timeout=t) as http:
            r = await http.post(url, headers=headers, content=raw)
    except httpx.RequestError as e:
        raise GpPackerError(f"request failed: {type(e).__name__}: {e}") from e

    status = r.status_code
    if status in (200, 201, 202, 204):
        return status
    detail: Optional[str] = None
    try:
        data: Any = r.json()
        if isinstance(data, dict):
            detail = data.get("detail")
    except Exception:  # noqa: BLE001
        detail = None

    if status in (401, 403, 410):
        raise GpPackerAuthError(f"HTTP {status}: {detail or 'auth failed'}",
                                status=status, detail=detail)
    if status == 429:
        raise GpPackerRateLimited(f"HTTP 429: {detail or 'rate limit exceeded'}",
                                  status=429, detail=detail)
    raise GpPackerError(f"HTTP {status}: {detail or 'error'}", status=status, detail=detail)
