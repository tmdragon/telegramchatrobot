"""对外接口的 KEY 提取与校验。

/api/v1 的查询接口和通知接口共用同一套"三种带 KEY 的方式"：
Authorization: Bearer / X-API-Key / ?key=。

比对用 hmac.compare_digest（常量时间），避免响应时间差异泄露 KEY。
按 utf-8 字节比：str 版本的 compare_digest 不接受非 ASCII，会抛 TypeError。
"""
from __future__ import annotations

import hmac
from typing import Optional

from fastapi import HTTPException, Request


def extract_key(request: Request) -> Optional[str]:
    """从三种位置取 KEY。顺序即优先级。都没给返回 None。"""
    auth = request.headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        candidate = auth[len("bearer "):].strip()
        if candidate:
            return candidate
    header_key = (request.headers.get("X-API-Key") or "").strip()
    if header_key:
        return header_key
    query_key = (request.query_params.get("key") or "").strip()
    if query_key:
        return query_key
    return None


def require_key(request: Request, expected: str) -> None:
    """校验 KEY。

    缺失 → 401 missing api key；不匹配 → 401 invalid api key。
    """
    provided = extract_key(request)
    if not provided:
        raise HTTPException(status_code=401, detail="missing api key")
    if not expected:
        raise HTTPException(status_code=401, detail="invalid api key")
    if not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        raise HTTPException(status_code=401, detail="invalid api key")
