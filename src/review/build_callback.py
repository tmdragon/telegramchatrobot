"""构建回调的令牌与结果落库。

从 :mod:`src.review.build` 拆出来（那边是编排，这边是「回调这条线上的纯逻辑」）：
回调接口和轮询共用 :func:`record_build_result`，保证「只认第一次终态结果」。

安全约束：

- 回调令牌按任务一次性生成，**只存 SHA256 哈希**；明文只出现在 callback_url 里。
- 对方不转发我们的 Bearer token，所以令牌只能放在 URL 里；它是一次性、绑定单个任务的，
  拿到也只能「给这个任务报一次构建结果」。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import secrets
from datetime import datetime, timezone
from typing import Optional
from urllib.parse import urlsplit

from src.gp_packer_builds import build_status
from src.models.review import ReviewBuild
from src.store.review_build import ReviewBuildStore

CALLBACK_PATH = "/api/review/build-callback"


def mint_callback_token() -> tuple[str, str]:
    """返回 (明文令牌, sha256 哈希)。明文只用来拼 callback_url，不落库。"""
    token = secrets.token_urlsafe(32)
    return token, hash_token(token)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def token_matches(stored_hash: str, token: str) -> bool:
    if not stored_hash or not token:
        return False
    return hmac.compare_digest(stored_hash, hash_token(token))


def validate_callback_base(base_url: str) -> str:
    """对方要求 callback_url 是公网 HTTPS、443 端口；不合规就别发请求。"""
    base = (base_url or "").strip().rstrip("/")
    if not base:
        raise ValueError("回调 base URL 没配置")
    parts = urlsplit(base)
    if parts.scheme.lower() != "https":
        raise ValueError("构建回调地址必须是 https")
    if parts.port not in (None, 443):
        raise ValueError("构建回调地址必须是 443 端口")
    if not parts.netloc:
        raise ValueError("构建回调地址缺少主机名")
    return base


def build_callback_url(base_url: str, task_id: str, token: str) -> str:
    """拼回调地址。base 不合规时抛 ValueError（调用方包成 BuildError）。"""
    return f"{validate_callback_base(base_url)}{CALLBACK_PATH}/{task_id}?token={token}"


def record_build_result(
    store: ReviewBuildStore, task_id: str, payload: dict
) -> Optional[ReviewBuild]:
    """把终态结果落库。已处理过 / 不匹配返回 None（调用方按「无效」处理）。"""
    row = store.get(task_id)
    if row is None or row.result_received:
        return None
    if not _payload_matches(row, payload):
        return None
    return apply_result(store, row, payload)


def apply_result(store: ReviewBuildStore, row: ReviewBuild, payload: dict) -> ReviewBuild:
    """把一次终态结果写进构建记录。"""
    row.status = build_status(payload) or row.status
    version = payload.get("version_code")
    if isinstance(version, int):
        row.version_code = version
    artifacts = payload.get("artifacts")
    row.artifacts = (
        json.dumps(artifacts, ensure_ascii=False, sort_keys=True)
        if isinstance(artifacts, list)
        else None
    )
    error = payload.get("error")
    row.error = str(error)[:200] if error else None
    row.result_received = True
    row.updated_at = datetime.now(timezone.utc)
    return store.save(row)


def _payload_matches(row: ReviewBuild, payload: dict) -> bool:
    if row.build_id is not None:
        try:
            if int(payload.get("id")) != int(row.build_id):
                return False
        except (TypeError, ValueError):
            return False
    appid = str(payload.get("appid") or "").strip()
    if appid and appid.lower() != row.appid.lower():
        return False
    return True
