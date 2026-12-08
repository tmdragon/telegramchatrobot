"""分享链接 → 来源 / 对方编号 / 访问密码。

加机器时用户粘贴一段分享内容（跟表格里那一格一样的写法），这里把能认的都认出来，
用户确认即可；也允许完全手填（外部来源的链接没有固定格式）。
"""
from __future__ import annotations

import re
from typing import Optional

from src.web.vps_info import VpsInfoError, parse_vps_info

PROVIDER_KUNIAO = "kuniao"      # 库鸟云
PROVIDER_ZHANFU = "zhanfu"      # 战斧云
PROVIDER_EXTERNAL = "external"  # 外部其他人给的

PROVIDER_LABELS = {
    PROVIDER_KUNIAO: "库鸟云",
    PROVIDER_ZHANFU: "战斧云",
    PROVIDER_EXTERNAL: "外部",
}

# 域名 → 来源。没认出来就留空，让用户自己选。
_DOMAIN_PROVIDERS = (
    ("kuniaovps.com", PROVIDER_KUNIAO),
    ("zhanfu", PROVIDER_ZHANFU),
    ("zhanfuyun", PROVIDER_ZHANFU),
)

# 对方平台的机器编号：分享链接路径里的 /i/remote/<id>
_REMOTE_ID_RE = re.compile(r"/remote/([A-Za-z0-9_-]{2,})")


def detect_provider(url: str) -> Optional[str]:
    host = (url or "").lower()
    for needle, provider in _DOMAIN_PROVIDERS:
        if needle in host:
            return provider
    return None


def parse_share_text(text: str) -> dict:
    """解析粘贴的内容。

    Returns: ``{"ok", "share_url", "password", "provider", "external_no", "expires_at", "error"}``
    —— 认不出的字段留空串/None，由用户补。``expires_at`` 是 ISO8601（带 +08:00）或 None。
    """
    raw = (text or "").strip()
    if not raw:
        return {"ok": False, "error": "内容为空", "share_url": "", "password": "",
                "provider": None, "external_no": None, "expires_at": None}
    try:
        access = parse_vps_info(raw)
    except VpsInfoError as exc:
        # 没有「访问密码：」这类标签时，退一步：只把链接抠出来，密码留空让用户填。
        url_match = re.search(r"https?://\S+", raw)
        if not url_match:
            return {"ok": False, "error": str(exc), "share_url": "", "password": "",
                    "provider": None, "external_no": None, "expires_at": None}
        url = url_match.group(0)
        return {
            "ok": True, "error": "", "share_url": url, "password": "",
            "provider": detect_provider(url),
            "external_no": _external_no(url),
            "expires_at": None,
        }
    return {
        "ok": True,
        "error": "",
        "share_url": access.url,
        "password": access.password,
        "provider": detect_provider(access.url),
        "external_no": _external_no(access.url),
        "expires_at": access.expires_at.isoformat() if access.expires_at else None,
    }


def _external_no(url: str) -> Optional[str]:
    match = _REMOTE_ID_RE.search(url or "")
    return match.group(1) if match else None
