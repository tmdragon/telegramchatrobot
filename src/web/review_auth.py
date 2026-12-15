"""Session authentication shared by the review API and the review pages.

浏览器端使用会话 cookie（只存 session id），静态 review_api_key 只保留给非浏览器客户端
（`X-Review-API-Key` 请求头）。登录失败按来源地址限流。
"""
from __future__ import annotations

import re
import secrets
import time
from datetime import datetime, timedelta, timezone

from src.models.review import ReviewSession
from src.store.db import Store

SESSION_COOKIE = "review_session"
# 会话有效期：8 小时会让每天至少中断一次（往往是点「保存」才发现要重新登录）。
# 改成 24 小时；登录时下发的 cookie max_age 用同一个值（见 src/web/routes/review_pages.py）。
# 鉴权方式、权限与 API key 逻辑都不变。
SESSION_TTL = timedelta(hours=24)
API_KEY_ACTOR = "api-key"
DEFAULT_ACTOR = "web"

_ACTOR_RE = re.compile(r"^[A-Za-z0-9_\-一-鿿 .@]{1,50}$")


def sanitize_actor(value: str | None) -> str:
    """登录时提交的操作人标识；不合法或留空则回落到默认值。"""
    if not isinstance(value, str):
        return DEFAULT_ACTOR
    candidate = value.strip()
    if not candidate or not _ACTOR_RE.fullmatch(candidate):
        return DEFAULT_ACTOR
    return candidate


class LoginRateLimiter:
    """按来源地址统计登录失败次数，超过阈值在窗口内拒绝。

    注意：部署在反向代理后面时 `request.client.host` 是代理地址，会把所有用户算成同一个来源；
    需要按真实客户端区分时，应在可信代理层注入并只信任该层的转发头。
    """

    def __init__(self, max_failures: int = 5, window_seconds: int = 300):
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        recent = [t for t in self._failures.get(key, []) if now - t < self.window_seconds]
        if recent:
            self._failures[key] = recent
        else:
            self._failures.pop(key, None)
        return len(recent) < self.max_failures

    def record_failure(self, key: str) -> None:
        now = time.monotonic()
        self._failures.setdefault(key, []).append(now)

    def reset(self, key: str | None = None) -> None:
        if key is None:
            self._failures.clear()
        else:
            self._failures.pop(key, None)


def create_session(store: Store, actor: str, now: datetime | None = None) -> ReviewSession:
    created = now or datetime.now(timezone.utc)
    session = ReviewSession(
        session_id=secrets.token_urlsafe(32),
        actor=actor,
        created_at=created,
        expires_at=created + SESSION_TTL,
    )
    store.create_review_session(session)
    return session


def resolve_session(store: Store, session_id: str | None, now: datetime | None = None) -> ReviewSession | None:
    if not session_id:
        return None
    session = store.get_review_session(session_id)
    if session is None or session.revoked:
        return None
    if (now or datetime.now(timezone.utc)) >= session.expires_at:
        return None
    return session


def authenticate(
    store: Store,
    configured_key: str,
    header_key: str | None,
    session_id: str | None,
    now: datetime | None = None,
) -> tuple[str, str | None] | None:
    """返回 (actor, actor_id)；未配置密钥或凭据无效时返回 None。"""
    if not isinstance(configured_key, str) or not configured_key:
        return None
    if header_key and secrets.compare_digest(header_key, configured_key):
        return API_KEY_ACTOR, None
    session = resolve_session(store, session_id, now)
    if session is None:
        return None
    return session.actor, session.session_id[:8]
