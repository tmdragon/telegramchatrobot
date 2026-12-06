"""产物下载链接（artifact_url 列）的有效期判定。

链接形态（技术打包后给的签名直链）：

    https://<gp_packer_base>/d/library?expires=<unix 时间戳>&path=...&sig=...&v=...

`expires` 是签名过期时间，实测比生成时间晚约 24 小时。过期后链接直接失效，
而自动化每次跑之前都要能重新拿到可用链接，所以页面上必须一眼看出
"这条链接还能不能用"，而不是等下载 403 才发现。

判定只依赖 URL 的 `expires` 参数：
- 徽章文案与样式只由解析出的状态决定，绝不回显 URL 本身（链接带 `sig`）。
- 非 http(s) 链接一律当"没有有效期信息"，不在这里重复判断安全性。
"""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional
from urllib.parse import parse_qs, urlsplit

from src.web.filters import humanize_duration

# 剩余时间低于这个值就提示"即将过期"：链接寿命约 24 小时，2 小时足够重新找技术要一次。
EXPIRY_WARNING_SECONDS = 2 * 3600

# expires 的单位靠一条真实链接推断（比生成时间晚约 86453 秒 → 秒）。
# 为了不把"猜错单位"变成静默的过期误报，>= 这个值的一律按毫秒处理：
# 1e11 秒是公元 5138 年，1e11 毫秒是 1973 年，现代时间戳不会落在两者的重叠区。
_MS_THRESHOLD = 100_000_000_000

_HTTP_SCHEMES = {"http", "https"}


def _expires_raw(url: Any) -> Optional[str]:
    """取 URL query 里的 expires 原始值。

    返回 None 表示"这条链接根本没有 expires 参数"（普通直链，不谈有效期）；
    返回空串表示"有 expires 但是空的"，属于无法识别。
    """
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if not candidate:
        return None
    parts = urlsplit(candidate)
    if parts.scheme.lower() not in _HTTP_SCHEMES:
        return None
    values = parse_qs(parts.query, keep_blank_values=True).get("expires")
    if not values:
        return None
    return values[0].strip()


def parse_expires(url: Any) -> Optional[datetime]:
    """把 expires 解析成 UTC datetime；缺失、非数字、越界都返回 None。"""
    raw = _expires_raw(url)
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        return None
    if value >= _MS_THRESHOLD:
        value //= 1000
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _result(state: str, text: str, title: str, seconds_left: Optional[int]) -> dict:
    return {"state": state, "text": text, "title": title, "seconds_left": seconds_left}


def describe_expiry(url: Any, now: Optional[datetime] = None) -> dict:
    """链接 → 徽章信息。

    state:
      - "unknown" 链接里没有 expires（普通直链），text 为空 → 模板不渲染徽章
      - "invalid" 有 expires 但解析不出来，提示人工核对
      - "expired" 已过期（seconds_left <= 0）
      - "soon"    即将过期（剩余 <= EXPIRY_WARNING_SECONDS）
      - "ok"      剩余时间充足
    """
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=timezone.utc)

    raw = _expires_raw(url)
    if raw is None:
        return _result("unknown", "", "", None)

    expires = parse_expires(url)
    if expires is None:
        return _result("invalid", "有效期无法识别", "", None)

    seconds_left = int((expires - reference).total_seconds())
    title = f"过期时间 {expires:%Y-%m-%d %H:%M} UTC"
    if seconds_left <= 0:
        return _result("expired", f"链接已过期 {humanize_duration(-seconds_left)}", title, seconds_left)
    if seconds_left <= EXPIRY_WARNING_SECONDS:
        return _result("soon", f"即将过期 · 剩 {humanize_duration(seconds_left)}", title, seconds_left)
    return _result("ok", f"有效期剩 {humanize_duration(seconds_left)}", title, seconds_left)
