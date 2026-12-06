"""提审产物落地：把项目表里的下载链接交给项目 VPS 的 HTTP 服务去拉。

设计要点：
- VPS 侧接口还没定，所以调用方式全部走配置（URL 模板 + 方法 + 认证头 + 响应字段），
  改配置就能适配实际接口，不用改代码。
- 令牌和完整下载链接不进错误信息、日志和审计：VPS 调用失败时只回状态码和简短原因。
- 期望 sha256 来自项目表，实际 sha256 由 VPS 响应返回；两者都在且不一致即失败。
  只有实际值和期望值都拿到并相等时才算"已校验"。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, urlsplit

import httpx

# 模板里可用的占位符。值一律显式替换，不用 str.format：链接里可能带 { } 和 &。
PLACEHOLDERS = ("base", "url", "token", "sha256", "filename")
# base 本身就是 URL（scheme + host + path），不能再编码，否则会变成相对路径。
_RAW_PLACEHOLDERS = frozenset({"base"})
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ALLOWED_SCHEMES = {"http", "https"}


class ArtifactStagingError(Exception):
    """配置或参数不合法。消息里不含令牌，也不含完整链接。"""


@dataclass(frozen=True)
class ArtifactStagingConfig:
    token: str
    pull_url_template: str
    pull_method: str = "GET"
    timeout_seconds: int = 120
    auth_header: str = ""
    target_filename: str = "latest.aab"
    sha256_field: str = "sha256"

    @classmethod
    def from_app_config(cls, cfg) -> "ArtifactStagingConfig | None":
        """令牌或 URL 模板缺失时返回 None：产物落地视为未启用。"""
        token = (getattr(cfg, "artifact_download_token", "") or "").strip()
        template = (getattr(cfg, "artifact_pull_url_template", "") or "").strip()
        if not token or not template:
            return None
        return cls(
            token=token,
            pull_url_template=template,
            pull_method=(getattr(cfg, "artifact_pull_method", "GET") or "GET").strip().upper(),
            timeout_seconds=int(getattr(cfg, "artifact_pull_timeout_seconds", 120) or 120),
            auth_header=(getattr(cfg, "artifact_pull_auth_header", "") or "").strip(),
            target_filename=(
                getattr(cfg, "artifact_target_filename", "latest.aab") or "latest.aab"
            ).strip(),
            sha256_field=(getattr(cfg, "artifact_pull_sha256_field", "sha256") or "").strip(),
        )


@dataclass(frozen=True)
class PullResult:
    ok: bool
    sha256: str | None = None
    verified: bool = False
    error: str | None = None
    http_status: int | None = None


def normalize_sha256(value: object) -> str | None:
    """把 'B5:96:…' / 大写 / 带空格的写法统一成 64 位小写十六进制；不合法返回 None。"""
    if value is None:
        return None
    cleaned = re.sub(r"[\s:-]", "", str(value)).lower()
    return cleaned if _SHA256_RE.fullmatch(cleaned) else None


def require_http_url(name: str, value: str) -> str:
    candidate = (value or "").strip()
    parts = urlsplit(candidate)
    if parts.scheme not in _ALLOWED_SCHEMES or not parts.netloc:
        raise ArtifactStagingError(f"{name} must be an http(s) URL")
    return candidate


def render_url_template(template: str, values: dict) -> str:
    """替换占位符；除 base 外一律 URL 编码，避免链接里的 & ? 破坏模板结构。"""
    out = template
    for key in PLACEHOLDERS:
        value = str(values.get(key, ""))
        if key not in _RAW_PLACEHOLDERS:
            value = quote(value, safe="")
        out = out.replace("{" + key + "}", value)
    return out


def render_header_template(template: str, values: dict) -> str:
    """认证头不做 URL 编码，但拒绝换行——否则令牌里的换行会变成头注入。"""
    out = template
    for key in PLACEHOLDERS:
        out = out.replace("{" + key + "}", str(values.get(key, "")))
    if "\r" in out or "\n" in out:
        raise ArtifactStagingError("artifact pull auth header must not contain newlines")
    return out


def build_pull_request(
    config: ArtifactStagingConfig,
    *,
    base_url: str,
    artifact_url: str,
    expected_sha256: str | None = None,
) -> tuple[str, str, dict[str, str]]:
    """返回 (method, target_url, headers)。调用方负责发请求。"""
    base = require_http_url("vps file service base", base_url)
    if "?" in base or "#" in base:
        # base 带 query/fragment 会和模板自己的 query 拼在一起，语义不可控。
        raise ArtifactStagingError("vps file service base must not contain a query or fragment")
    url = require_http_url("artifact url", artifact_url)
    values = {
        "base": base.rstrip("/"),
        "url": url,
        "token": config.token,
        "sha256": normalize_sha256(expected_sha256) or "",
        "filename": config.target_filename,
    }
    target = render_url_template(config.pull_url_template, values)
    headers: dict[str, str] = {}
    if config.auth_header:
        name, sep, value = render_header_template(config.auth_header, values).partition(":")
        if not sep or not name.strip() or not value.strip():
            raise ArtifactStagingError("artifact pull auth header must look like 'Name: value'")
        headers[name.strip()] = value.strip()
    return config.pull_method, target, headers


async def trigger_vps_pull(
    config: ArtifactStagingConfig,
    *,
    base_url: str,
    artifact_url: str,
    expected_sha256: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> PullResult:
    """让项目 VPS 去拉产物链接。失败时 error 里只有状态码和简短原因。"""
    try:
        method, target, headers = build_pull_request(
            config,
            base_url=base_url,
            artifact_url=artifact_url,
            expected_sha256=expected_sha256,
        )
    except ArtifactStagingError as exc:
        return PullResult(False, error=str(exc))

    owns_client = client is None
    http = client or httpx.AsyncClient(timeout=config.timeout_seconds)
    try:
        response = await http.request(method, target, headers=headers or None)
    except httpx.HTTPError as exc:
        # 只留异常类型：httpx 的消息里带完整 URL，而令牌可能在 query 里。
        return PullResult(False, error=f"vps pull request failed: {type(exc).__name__}")
    finally:
        if owns_client:
            await http.aclose()

    status = response.status_code
    if status < 200 or status >= 300:
        return PullResult(False, error=f"vps pull returned HTTP {status}", http_status=status)

    actual: str | None = None
    if config.sha256_field:
        try:
            payload = response.json()
        except ValueError:
            return PullResult(False, error="vps pull response is not JSON", http_status=status)
        if not isinstance(payload, dict):
            return PullResult(
                False, error="vps pull response is not a JSON object", http_status=status
            )
        actual = normalize_sha256(payload.get(config.sha256_field))
        if actual is None:
            return PullResult(
                False,
                error=f"vps pull response has no valid {config.sha256_field}",
                http_status=status,
            )

    expected = normalize_sha256(expected_sha256)
    if expected and actual:
        if expected != actual:
            return PullResult(
                False,
                sha256=actual,
                error="artifact sha256 does not match the sheet value",
                http_status=status,
            )
        return PullResult(True, sha256=actual, verified=True, http_status=status)
    # 只有一方有哈希：照常成功，但不算校验过，审计里要能看出来。
    return PullResult(True, sha256=actual or expected, verified=False, http_status=status)
