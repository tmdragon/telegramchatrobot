"""产物下载链接的有效期判定（src/web/artifact_links.py）。

签名直链约 24 小时过期，过期后自动化会直接下载失败，所以页面必须能提前看出来。
这里钉住三件事：单位（秒/毫秒）、边界（soon/expired 的分界）、以及文案里绝不回显链接
（链接带 sig）。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from src.web.artifact_links import (
    EXPIRY_WARNING_SECONDS,
    describe_expiry,
    parse_expires,
)

NOW = datetime(2026, 12, 7, 0, 0, tzinfo=timezone.utc)
BASE = "https://gp.invalid/d/library?path=upload%2Faab%2FPRJ-001-release.aab&sig=FAKESIG&v=abc"


def _url(expires) -> str:
    return f"https://gp.invalid/d/library?expires={expires}&path=upload%2Faab%2FPRJ-001-release.aab&sig=FAKESIG&v=abc"


def test_parse_expires_reads_seconds():
    assert parse_expires(_url(1796578357)) == datetime.fromtimestamp(1796578357, tz=timezone.utc)


def test_parse_expires_accepts_milliseconds():
    """单位只有一条真实链接佐证（秒）；万一技术改成毫秒，不能静默当成 1973 年。"""
    ms = 1796578357000
    assert parse_expires(_url(ms)) == datetime.fromtimestamp(ms // 1000, tz=timezone.utc)


def test_parse_expires_returns_none_without_expires_param():
    assert parse_expires(BASE) is None


def test_parse_expires_returns_none_for_unparsable_values():
    for bad in ["abc", "", "   ", "12.5", "1e9", "NaN"]:
        assert parse_expires(_url(bad)) is None, bad


def test_parse_expires_returns_none_for_out_of_range_timestamp():
    assert parse_expires(_url(10 ** 18)) is None


def test_parse_expires_ignores_non_http_links():
    assert parse_expires("javascript:alert(1)?expires=1796578357") is None
    assert parse_expires("") is None
    assert parse_expires(None) is None


def test_parse_expires_ignores_expires_in_fragment():
    assert parse_expires("https://gp.invalid/d/library#expires=1796578357") is None


def test_describe_expiry_ok():
    result = describe_expiry(_url(int((NOW + timedelta(hours=20)).timestamp())), now=NOW)

    assert result["state"] == "ok"
    assert result["text"] == "有效期剩 20 小时"
    assert result["seconds_left"] == 20 * 3600


def test_describe_expiry_warns_when_close_to_expiry():
    result = describe_expiry(_url(int((NOW + timedelta(hours=1)).timestamp())), now=NOW)

    assert result["state"] == "soon"
    assert "即将过期" in result["text"]


def test_describe_expiry_boundary_is_inclusive():
    at_boundary = int((NOW + timedelta(seconds=EXPIRY_WARNING_SECONDS)).timestamp())
    assert describe_expiry(_url(at_boundary), now=NOW)["state"] == "soon"
    assert describe_expiry(_url(at_boundary + 1), now=NOW)["state"] == "ok"


def test_describe_expiry_expired_includes_how_long_ago():
    result = describe_expiry(_url(int((NOW - timedelta(hours=3)).timestamp())), now=NOW)

    assert result["state"] == "expired"
    assert result["text"] == "链接已过期 3 小时"
    assert result["seconds_left"] == -3 * 3600


def test_describe_expiry_exactly_now_is_expired():
    assert describe_expiry(_url(int(NOW.timestamp())), now=NOW)["state"] == "expired"


def test_describe_expiry_without_expires_param_renders_no_badge():
    result = describe_expiry(BASE, now=NOW)

    assert result["state"] == "unknown"
    assert result["text"] == ""


def test_describe_expiry_flags_unreadable_expires():
    result = describe_expiry(_url("not-a-timestamp"), now=NOW)

    assert result["state"] == "invalid"
    assert result["text"] == "有效期无法识别"


def test_describe_expiry_treats_naive_now_as_utc():
    naive = datetime(2026, 12, 7, 0, 0)
    aware = NOW
    assert describe_expiry(_url(1796578357), now=naive) == describe_expiry(_url(1796578357), now=aware)


def test_describe_expiry_never_echoes_the_link_or_signature():
    result = describe_expiry(_url(int((NOW + timedelta(hours=5)).timestamp())), now=NOW)

    blob = f"{result['text']}|{result['title']}|{result['state']}"
    assert "FAKESIG" not in blob
    assert "sig=" not in blob
    assert "gp.invalid" not in blob
    assert "PRJ-001" not in blob


def test_describe_expiry_title_carries_absolute_expiry_time():
    expires = int((NOW + timedelta(hours=5)).timestamp())
    result = describe_expiry(_url(expires), now=NOW)

    assert result["title"].startswith("过期时间 ")
    assert result["title"].endswith("UTC")
