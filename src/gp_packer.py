"""gp-packer-server API client。

提供：
- list_appids() - 拿全量 appid 列表
- get_info(appid) - 拿 /info（jks_sha256 等）
- get_public_link(appid, type_) - 取产物公开下载链接及元数据（/api/v1/public-link，需 files 授权；链接不过期且跨重建稳定）
- get_me() - 看当前 token 的身份与 grants（排查 403 用）
- extract_public_link(payload) - 从 public-link 响应里兜底挑出 http(s) 链接（url 字段缺失时才用）
- resolve_canonical_appid(project_id) - 大小写不敏感地把 project_id 解析为
  server 上的 appid（用 5min TTL 缓存）；三级匹配：完整名 → 括号前基础名 → 前缀
- strip_paren_suffix(project_id) - 截掉括号后缀,取基础名（TTR-0680(6514b) → TTR-0680）
- appid_candidates(project_id) - 按尝试顺序列出查找键（用于错误文案）
- parse_properties(text) - 解析 Java .properties 文本为 dict（用于读 hashKey 等字段）

错误层级（定义在 :mod:`src.gp_packer_errors`，这里 re-export）：
- GpPackerError 通用
- GpPackerNotFound 404
- GpPackerAuthError 401/403/410
- GpPackerRateLimited 429
- GpPackerConflict 409（同一 appid 已有构建在跑）
"""
from __future__ import annotations

import configparser
import json
import time
from typing import Any, Iterator, Optional
from urllib.parse import quote, urlsplit

import httpx

from src.gp_packer_builds import BuildsMixin
from src.gp_packer_errors import (
    GpPackerAuthError,
    GpPackerConflict,
    GpPackerError,
    GpPackerNotFound,
    GpPackerRateLimited,
)

__all__ = [
    "GpPackerAuthError",
    "GpPackerClient",
    "GpPackerConflict",
    "GpPackerError",
    "GpPackerNotFound",
    "GpPackerRateLimited",
    "appid_candidates",
    "extract_public_link",
    "parse_properties",
    "strip_paren_suffix",
]


class GpPackerClient(BuildsMixin):
    """gp-packer-server async HTTP client.

    配置来自 AppConfig.gp_packer_token / gp_packer_base_url。
    token 为空时构造抛 ValueError;调用方应在路由层判断
    `app.state.gp_packer_client is None` 返回 503 而非构造空 client。

    构建相关方法（create_build / get_build / list_builds）来自
    :class:`src.gp_packer_builds.BuildsMixin`。
    """

    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        timeout: float = 15.0,
        appid_cache_ttl: float = 300.0,
    ) -> None:
        if not token:
            raise ValueError("GpPackerClient: token is required")
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._appid_cache: dict[str, str] = {}  # lowercase -> canonical
        self._appid_cache_ts: float = 0.0
        self._appid_cache_ttl = appid_cache_ttl

    # ---------- HTTP ----------

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"}

    @staticmethod
    def _extract_detail(r: httpx.Response) -> Optional[str]:
        try:
            data = r.json()
        except Exception:
            return None
        if isinstance(data, dict):
            return data.get("detail")
        return None

    async def _get_json(self, path: str) -> Any:
        """GET 并返回解析后的 JSON。多数端点返回 dict；public-link 可能返回裸字符串。"""
        url = f"{self.base_url}{path}"
        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                r = await client.get(url, headers=self._headers())
        except httpx.RequestError as e:
            raise GpPackerError(f"request failed: {type(e).__name__}: {e}") from e

        if r.status_code == 200:
            return r.json()
        if r.status_code == 404:
            # 404 的含义随端点而变（keys: appid 不在磁盘；public-link: 该类型没有构建）。
            # 所以把服务端 detail 原样带上，别在这里写死成 "appid not found"。
            detail = self._extract_detail(r)
            raise GpPackerNotFound(detail or "not found", status=404, detail=detail)
        if r.status_code in (401, 403):
            detail = self._extract_detail(r)
            raise GpPackerAuthError(
                detail or "auth failed",
                status=r.status_code,
                detail=detail,
            )
        if r.status_code == 410:
            raise GpPackerAuthError(
                "token expired",
                status=410,
                detail=self._extract_detail(r),
            )
        if r.status_code == 429:
            raise GpPackerRateLimited("rate limit exceeded", status=429)
        # 4xx/5xx fallback
        raise GpPackerError(
            f"HTTP {r.status_code}",
            status=r.status_code,
            detail=self._extract_detail(r),
        )

    # ---------- Public API ----------

    async def list_appids(self) -> list[str]:
        """全量可见 appid 列表。"""
        data = await self._get_json("/api/v1/keys/")
        return list(data.get("appids", []))

    async def get_info(self, appid: str) -> dict:
        """/info 响应原始 dict（jks_sha256 / jks_size / main_activity / properties）。"""
        return await self._get_json(f"/api/v1/keys/{appid}/info")

    async def get_public_link(self, appid: str, *, type_: str = "aab") -> dict:
        """取某 appid 某类型的公开下载链接及其元数据。

        GET /api/v1/public-link/{appid}?type={type}

        按官方文档（与早先手工给的 /d/library?expires=... 签名链接不是一回事）：
        - 授权要 **files** grant，不是 keys。没有 → 403 forbidden。
        - appid 先精确匹配，没有则接受"唯一的大小写不敏感匹配"，所以这里把
          project_id 原样传过去，不额外解析规范名（解析要 keys 授权 + 一次 /keys/ 列表调用）。
        - 返回的 url **不过期、且跨重建稳定**：签名只覆盖 appid 与文件类型，
          重建后同一个 url 指向更新的文件。因此不需要"每次跑之前重新获取"。
        - url 本身是凭据：持有者无需 token 即可下载，吊销 token 也不会让已发出的链接失效。
          所以别把它写进共享范围超出预期的地方（表格、群消息、日志）。
        - 404 = 该 appid 没有这个类型的构建，或被隐藏前缀过滤；400 = type 不是 apk/aab。

        返回 dict：url / appid / filetype / filename / size / sha256 / modified_at。
        """
        path = f"/api/v1/public-link/{quote(appid, safe='')}?type={quote(type_, safe='')}"
        payload = await self._get_json(path)
        if not isinstance(payload, dict):
            raise GpPackerError("public-link response is not a JSON object", status=200)
        url = payload.get("url")
        if not _is_http_url(url):
            # 文档保证字段名就是 url；只有它缺失或不是 http(s) 时才退到形状识别兜底，
            # 且仍然要求 http(s)——绝不把 javascript: 之类当成下载链接返回。
            url = extract_public_link(payload)
        if not url:
            raise GpPackerError("public-link response has no http(s) url", status=200)
        return {
            "url": url,
            "appid": payload.get("appid"),
            "filetype": payload.get("filetype"),
            "filename": payload.get("filename"),
            "size": payload.get("size"),
            "sha256": payload.get("sha256"),
            "modified_at": payload.get("modified_at"),
        }

    async def get_me(self) -> dict:
        """GET /api/v1/me —— 当前 token 的身份与 grants。

        public-link 报 403 时先看这里：它要的是 files 授权，只有 keys 授权是不够的。
        """
        return await self._get_json("/api/v1/me")

    # ---------- 大小写不敏感 ----------

    async def _ensure_appid_cache(self) -> dict[str, str]:
        """返回 {lowercase: canonical} map,5 分钟 TTL。"""
        now = time.monotonic()
        if self._appid_cache and (now - self._appid_cache_ts) < self._appid_cache_ttl:
            return self._appid_cache
        appids = await self.list_appids()
        self._appid_cache = {a.lower(): a for a in appids}
        self._appid_cache_ts = now
        return self._appid_cache

    async def resolve_canonical_appid(self, project_id: str) -> Optional[str]:
        """大小写不敏感地把 project_id 解析为 server 上的 appid。

        三级匹配:
        1. 完整 project_id 精确匹配(项目名与 server 完全一致时走这条)
        2. 括号前基础名精确匹配(TTR-0680(6514b) → TTR-0680)
        3. 基础名前缀匹配(TTR-0680( → TTR-0680(6541B))

        第 2/3 级是因为 sheet 里的项目名与 server 上的 appid 括号后缀可能不同
        (例:sheet 是 TTR-0680(6514b),server 是 TTR-0680(6541B))。

        返回 None 表示:project 不在 server(或 token 没 grant 覆盖)。
        区分 "项目不在" vs "网络/认证失败":通过外层捕获 GpPackerError。
        """
        m = await self._ensure_appid_cache()
        # 1/2 级:完整名 + 括号前基础名,精确匹配
        for key in appid_candidates(project_id):
            hit = m.get(key.lower())
            if hit is not None:
                return hit
        base = strip_paren_suffix(project_id)
        if base == project_id:
            return None
        # 3 级:前缀匹配 base + "(" / base + "（"
        prefixes = (base.lower() + "(", base.lower() + "（")
        matches = [
            a for a in m.values()
            if a.lower().startswith(prefixes[0]) or a.lower().startswith(prefixes[1])
        ]
        if not matches:
            return None
        # 多个候选时优先选括号后缀与项目名一致的那个(项目名理论上唯一,这是兜底)
        want = _paren_suffix(project_id)
        for a in matches:
            if _paren_suffix(a) == want:
                return a
        return matches[0]

    # ---------- 测试/调试辅助 ----------

    def invalidate_appid_cache(self) -> None:
        """强制下次 resolve_canonical_appid 重新拉。测试用。"""
        self._appid_cache = {}
        self._appid_cache_ts = 0.0


# ---------- 项目名 → 查找键 ----------

# 左括号:半角 + 全角
_PAREN_OPENERS = ("(", "（")


def strip_paren_suffix(project_id: str) -> str:
    """截掉第一个左括号及其之后的内容,返回基础名。

    sheet 里的项目名可能带构建后缀(如 TTR-0680(6514b)),而 server 上的 appid
    后缀可能不同(如 TTR-0680(6541B))或干脆没有括号 —— 基础名才是稳定的查找键。

    没有左括号、或左括号前没有可用内容时,原样返回。
    """
    positions = [i for i in (project_id.find(c) for c in _PAREN_OPENERS) if i != -1]
    if not positions:
        return project_id
    base = project_id[:min(positions)].strip()
    return base or project_id


def appid_candidates(project_id: str) -> list[str]:
    """按尝试顺序返回查找键:完整 project_id → 括号前基础名。

    用于错误文案(告诉用户试过哪些 key)。
    """
    candidates = [project_id]
    base = strip_paren_suffix(project_id)
    if base != project_id:
        candidates.append(base)
    return candidates


def _paren_suffix(text: str) -> str:
    """取第一对括号内的内容(小写)。没有括号返回 ""。"""
    positions = [(text.find(c), c) for c in _PAREN_OPENERS]
    positions = [(i, c) for i, c in positions if i != -1]
    if not positions:
        return ""
    start, opener = min(positions)
    closer = ")" if opener == "(" else "）"
    end = text.find(closer, start + 1)
    if end == -1:
        end = len(text)
    return text[start + 1:end].strip().lower()


def parse_properties(text: str) -> dict[str, str]:
    """解析 Java .properties 文本为 dict。空文本返回 {}。

    gp-packer /info 返回的 properties 字段是 verbatim 文件内容,UTF-8,
    \\n 分隔多行,格式是 `key=value`(无 [section] header)。

    configparser 需要 [section] header 且默认把 key 转小写(optionxform),
    这里手动改 optionxform 保留原始大小写(.properties 文件的 key 是大小写敏感的)。
    """
    if not text:
        return {}
    parser = configparser.ConfigParser()
    # 保留原始 key 大小写(默认会 lowercase → "hashKey" 变 "hashkey" 取不到)
    parser.optionxform = str
    try:
        parser.read_string("[default]\n" + text)
    except configparser.Error:
        return {}
    return {k: v for k, v in parser["default"].items()}


# ---------- public-link 响应 → 链接 ----------

# 常见字段名优先遍历；不认字段名也能工作，只是这些键先被看到。
_LINK_KEYS = (
    "url", "link", "public_link", "publicLink", "public_url", "publicUrl",
    "download_url", "downloadUrl", "signed_url", "signedUrl", "href",
)
_MAX_DEPTH = 6


def _is_http_url(value: Any) -> bool:
    """只认 http(s) 且带主机名的绝对链接；其它一律 False。"""
    if not isinstance(value, str):
        return False
    parts = urlsplit(value.strip())
    return parts.scheme.lower() in ("http", "https") and bool(parts.netloc)


def _iter_strings(payload: Any, depth: int = 0) -> Iterator[str]:
    """深度优先吐出 payload 里的字符串；常见链接字段名优先。"""
    if depth > _MAX_DEPTH:
        return
    if isinstance(payload, str):
        yield payload
    elif isinstance(payload, dict):
        for key in _LINK_KEYS:
            if key in payload:
                yield from _iter_strings(payload[key], depth + 1)
        for key, value in payload.items():
            if key in _LINK_KEYS:
                continue
            yield from _iter_strings(value, depth + 1)
    elif isinstance(payload, (list, tuple)):
        for item in payload:
            yield from _iter_strings(item, depth + 1)


def extract_public_link(payload: Any) -> Optional[str]:
    """兜底：从 public-link 响应里挑出 http(s) 链接；挑不到返回 None。

    官方文档里字段名就是 `url`，正常路径不会走到这里。只有当 `url` 缺失或不是
    http(s) 时才用它按形状找（带 expires/sig 的优先），避免因为服务端字段改名而整个功能挂掉。
    """
    candidates: list[str] = []
    for text in _iter_strings(payload):
        candidate = text.strip()
        if not candidate:
            continue
        if candidate[0] in "{[":
            # 响应可能是"JSON 字符串里再包一层 JSON"
            try:
                nested = json.loads(candidate)
            except ValueError:
                continue
            nested_url = extract_public_link(nested)
            if nested_url:
                candidates.append(nested_url)
            continue
        if _is_http_url(candidate):
            candidates.append(candidate)
    if not candidates:
        return None
    for candidate in candidates:
        query = urlsplit(candidate).query.lower()
        if "expires=" in query or "sig=" in query:
            return candidate
    return candidates[0]
