"""public-link 接口（产物公开下载链接）的客户端。

官方文档（gp-packer-server Public API）要点，测试按这些钉住：
- 授权要 **files** grant（不是 keys），没有 → 403 forbidden。
- appid 先精确匹配，没有则接受唯一的大小写不敏感匹配 → 客户端原样传 project_id，不解析规范名。
- 响应字段名就是 `url`；其余字段描述这个链接当前指向的构建。
- 返回的 url 不过期、跨重建稳定，且本身是凭据（持有即可无 token 下载）。
"""
from __future__ import annotations

import json
import unittest.mock as mock

import pytest

from src.gp_packer import (
    GpPackerAuthError,
    GpPackerClient,
    GpPackerError,
    GpPackerNotFound,
    extract_public_link,
)

# 文档里的路径形状是 /d/<appid>/<type>?sig=<截断 HMAC>；主机换成保留域名，测试不发网络请求。
SIGNED = "https://gp.invalid/d/kl-1090/aab?sig=FAKESIG0000000000"
PLAIN = "https://gp.invalid/files/kl-1090.aab"

DOC_PAYLOAD = {
    "appid": "kl-1090",
    "filetype": "aab",
    "url": SIGNED,
    "filename": "kl-1090-release.aab",
    "size": 41234567,
    "sha256": "9f2c" + "0" * 60,
    "modified_at": "2026-10-20T08:11:02",
    "downloads": 12,
}


def _recording_client(payload, status=200):
    """记录请求 URL 与请求头，便于断言端点与鉴权。"""
    calls: list[dict] = []

    class _Resp:
        def __init__(self):
            self.status_code = status
            self._payload = payload

        def json(self):
            if self._payload is None:
                raise ValueError("no json")
            return self._payload

    class _Client:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            calls.append({"url": url, "headers": headers or {}})
            return _Resp()

    return _Client(), calls


# ---------- get_public_link：端点、鉴权、返回形状 ----------

@pytest.mark.asyncio
async def test_get_public_link_hits_documented_endpoint_with_bearer_token():
    client, calls = _recording_client(DOC_PAYLOAD)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        result = await c.get_public_link("kl-1090")

    assert calls[0]["url"] == "https://gp.invalid/api/v1/public-link/kl-1090?type=aab"
    assert calls[0]["headers"]["Authorization"] == "Bearer tok"
    assert result["url"] == SIGNED


@pytest.mark.asyncio
async def test_get_public_link_returns_build_metadata():
    """filename/size/sha256 描述链接当前指向的构建——下载后要靠 sha256 校验。"""
    client, _ = _recording_client(DOC_PAYLOAD)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        result = await c.get_public_link("kl-1090")

    assert result == {
        "url": SIGNED,
        "appid": "kl-1090",
        "filetype": "aab",
        "filename": "kl-1090-release.aab",
        "size": 41234567,
        "sha256": DOC_PAYLOAD["sha256"],
        "modified_at": "2026-10-20T08:11:02",
    }


@pytest.mark.asyncio
async def test_get_public_link_passes_appid_verbatim_without_resolving_canonical():
    """服务端自己会做大小写不敏感匹配；客户端不该为此多打一次 /keys/（那还要 keys 授权）。"""
    client, calls = _recording_client(DOC_PAYLOAD)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        await c.get_public_link("KL-1090")

    assert len(calls) == 1
    assert "/api/v1/public-link/KL-1090?type=aab" in calls[0]["url"]
    assert "/api/v1/keys/" not in calls[0]["url"]


@pytest.mark.asyncio
async def test_get_public_link_quotes_appid_with_parentheses():
    client, calls = _recording_client(DOC_PAYLOAD)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        await c.get_public_link("TTR-0680(6541B)")

    assert "TTR-0680%286541B%29" in calls[0]["url"]


@pytest.mark.asyncio
async def test_get_public_link_passes_custom_type():
    client, calls = _recording_client(DOC_PAYLOAD)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        await c.get_public_link("kl-1090", type_="apk")

    assert calls[0]["url"].endswith("?type=apk")


@pytest.mark.asyncio
async def test_get_public_link_403_is_auth_error_with_server_detail():
    """没有 files 授权 → 403 forbidden；这是最常见的接入失败原因。"""
    client, _ = _recording_client({"detail": "forbidden"}, status=403)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        with pytest.raises(GpPackerAuthError) as exc:
            await c.get_public_link("kl-1090")

    assert exc.value.status == 403
    assert exc.value.detail == "forbidden"


@pytest.mark.asyncio
async def test_get_public_link_404_keeps_server_detail():
    """public-link 的 404 是"没有这个类型的构建"，不能被写死成 appid not found。"""
    client, _ = _recording_client({"detail": "not found"}, status=404)
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        with pytest.raises(GpPackerNotFound) as exc:
            await c.get_public_link("kl-1090")

    assert exc.value.status == 404
    assert exc.value.detail == "not found"


@pytest.mark.asyncio
async def test_get_public_link_rejects_non_http_url_field():
    """url 字段不是 http(s) 时不能原样返回——那可能是页面脚本或别的 scheme。"""
    client, _ = _recording_client({**DOC_PAYLOAD, "url": "javascript:alert(1)"})
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        with pytest.raises(GpPackerError) as exc:
            await c.get_public_link("kl-1090")

    assert "no http(s) url" in str(exc.value)


@pytest.mark.asyncio
async def test_get_public_link_falls_back_to_shape_when_url_key_missing():
    client, _ = _recording_client({"data": {"link": SIGNED}})
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        result = await c.get_public_link("kl-1090")

    assert result["url"] == SIGNED
    assert result["filename"] is None


@pytest.mark.asyncio
async def test_get_public_link_rejects_non_object_payload():
    client, _ = _recording_client("https://gp.invalid/d/kl-1090/aab?sig=X")
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        with pytest.raises(GpPackerError) as exc:
            await c.get_public_link("kl-1090")

    assert "not a JSON object" in str(exc.value)


# ---------- get_me ----------

@pytest.mark.asyncio
async def test_get_me_returns_token_identity_and_grants():
    client, calls = _recording_client({"id": 4, "name": "ci-runner", "grants": ["keys:*"]})
    with mock.patch("src.gp_packer.httpx.AsyncClient", return_value=client):
        c = GpPackerClient("https://gp.invalid", "tok")
        me = await c.get_me()

    assert calls[0]["url"] == "https://gp.invalid/api/v1/me"
    assert me["grants"] == ["keys:*"]


# ---------- extract_public_link：兜底形状识别 ----------

def test_extract_from_url_field():
    assert extract_public_link({"url": SIGNED}) == SIGNED


def test_extract_from_nested_object():
    assert extract_public_link({"data": {"link": SIGNED}, "ok": True}) == SIGNED


def test_extract_from_list():
    assert extract_public_link({"links": [PLAIN, SIGNED]}) == SIGNED


def test_extract_from_bare_string_body():
    assert extract_public_link(SIGNED) == SIGNED


def test_extract_from_json_encoded_string():
    assert extract_public_link(json.dumps({"public_link": SIGNED})) == SIGNED


def test_extract_prefers_signed_link_over_plain_one():
    payload = {"mirror": PLAIN, "download_url": SIGNED}
    assert extract_public_link(payload) == SIGNED


def test_extract_falls_back_to_plain_http_link():
    assert extract_public_link({"url": PLAIN}) == PLAIN


def test_extract_returns_none_without_any_http_url():
    for payload in [{"detail": "not found"}, {}, [], None, "", "not a url", {"url": "javascript:alert(1)"}]:
        assert extract_public_link(payload) is None, payload


def test_extract_ignores_non_http_schemes():
    assert extract_public_link({"url": "ftp://gp.invalid/a.aab"}) is None


def test_extract_survives_deeply_nested_payload():
    """递归有深度上限（6 层），再深就当没有链接——宁可报错也不要瞎猜。"""
    payload = {"a": {"b": {"c": {"d": {"e": {"f": {"g": {"url": SIGNED}}}}}}}}
    assert extract_public_link(payload) is None
