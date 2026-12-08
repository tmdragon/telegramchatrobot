"""gp-packer 构建 API 客户端（src/gp_packer_builds.py）的单测。

httpx 用 mock 拦截，**不真打网络**。
"""
from __future__ import annotations

import json
import unittest.mock as mock

import httpx
import pytest

from src.gp_packer import (
    GpPackerAuthError,
    GpPackerClient,
    GpPackerConflict,
    GpPackerError,
    GpPackerNotFound,
    GpPackerRateLimited,
)
from src.gp_packer_builds import build_status, is_terminal


class _Resp:
    def __init__(self, payload, status=200):
        self.status_code = status
        self._payload = payload
        self.text = json.dumps(payload)

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class _Client:
    """记录请求；按脚本依次返回响应。"""

    def __init__(self, responses):
        self._responses = list(responses)
        self.calls: list[dict] = []

    def __call__(self, *a, **kw):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def request(self, method, url, headers=None, json=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        item = self._responses.pop(0) if len(self._responses) > 1 else self._responses[0]
        if isinstance(item, Exception):
            raise item
        return item


def _patch(responses):
    client = _Client(responses)
    return mock.patch("httpx.AsyncClient", return_value=client), client


def _client() -> GpPackerClient:
    c = GpPackerClient("https://packer.invalid", "tok")
    c.rate_limit_backoff = 0.0  # 单测里不退避真睡
    return c


# ---------- create_build ----------


@pytest.mark.asyncio
async def test_create_build_posts_expected_body():
    patcher, http = _patch([_Resp({"id": 12, "appid": "PRJ-1", "status": "queued"}, 201)])
    with patcher:
        payload = await _client().create_build(
            "PRJ-1", build_type="aab", callback_url="https://gplove.me/api/review/build-callback/t?token=x"
        )
    assert payload["id"] == 12
    call = http.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://packer.invalid/api/v1/builds"
    assert call["headers"]["Authorization"] == "Bearer tok"
    assert call["json"] == {
        "appid": "PRJ-1",
        "build_type": "aab",
        "callback_url": "https://gplove.me/api/review/build-callback/t?token=x",
    }


@pytest.mark.asyncio
async def test_create_build_409_raises_conflict():
    patcher, _ = _patch([_Resp({"detail": "build already running"}, 409)])
    with patcher:
        with pytest.raises(GpPackerConflict) as exc:
            await _client().create_build("PRJ-1")
    assert exc.value.status == 409


@pytest.mark.asyncio
async def test_create_build_403_raises_auth_error():
    patcher, _ = _patch([_Resp({"detail": "forbidden"}, 403)])
    with patcher:
        with pytest.raises(GpPackerAuthError) as exc:
            await _client().create_build("PRJ-1")
    assert exc.value.status == 403


@pytest.mark.asyncio
async def test_create_build_400_raises_generic_error():
    patcher, _ = _patch([_Resp({"detail": "invalid callback url"}, 400)])
    with patcher:
        with pytest.raises(GpPackerError) as exc:
            await _client().create_build("PRJ-1")
    assert exc.value.status == 400
    assert exc.value.detail == "invalid callback url"


@pytest.mark.asyncio
async def test_create_build_without_id_is_rejected():
    patcher, _ = _patch([_Resp({"appid": "PRJ-1"}, 201)])
    with patcher:
        with pytest.raises(GpPackerError):
            await _client().create_build("PRJ-1")


# ---------- 429 退避 ----------


@pytest.mark.asyncio
async def test_rate_limit_is_retried_with_backoff_then_succeeds():
    patcher, http = _patch([
        _Resp({"detail": "rate limit exceeded"}, 429),
        _Resp({"detail": "rate limit exceeded"}, 429),
        _Resp({"id": 12, "status": "queued"}, 201),
    ])
    with patcher:
        payload = await _client().create_build("PRJ-1")
    assert payload["id"] == 12
    assert len(http.calls) == 3


@pytest.mark.asyncio
async def test_rate_limit_gives_up_after_retries():
    patcher, http = _patch([_Resp({"detail": "rate limit exceeded"}, 429)])
    with patcher:
        with pytest.raises(GpPackerRateLimited):
            await _client().create_build("PRJ-1")
    assert len(http.calls) == 3  # RATE_LIMIT_RETRIES


# ---------- get_build / list_builds ----------


@pytest.mark.asyncio
async def test_get_build_hits_id_endpoint():
    patcher, http = _patch([_Resp({"id": 12, "status": "succeeded"})])
    with patcher:
        payload = await _client().get_build(12)
    assert payload["status"] == "succeeded"
    assert http.calls[0]["url"] == "https://packer.invalid/api/v1/builds/12"


@pytest.mark.asyncio
async def test_get_build_appends_tail_query():
    patcher, http = _patch([_Resp({"id": 12, "status": "running"})])
    with patcher:
        await _client().get_build(12, tail=20)
    assert http.calls[0]["url"].endswith("/api/v1/builds/12?tail=20")


@pytest.mark.asyncio
async def test_get_build_404_raises_not_found():
    patcher, _ = _patch([_Resp({"detail": "not found"}, 404)])
    with patcher:
        with pytest.raises(GpPackerNotFound):
            await _client().get_build(999)


@pytest.mark.asyncio
async def test_list_builds_accepts_dict_and_list():
    patcher, _ = _patch([_Resp({"builds": [{"id": 1}, {"id": 2}]})])
    with patcher:
        assert [b["id"] for b in await _client().list_builds()] == [1, 2]

    patcher, _ = _patch([_Resp([{"id": 3}])])
    with patcher:
        assert [b["id"] for b in await _client().list_builds()] == [3]

    patcher, _ = _patch([_Resp({"unexpected": True})])
    with patcher:
        assert await _client().list_builds() == []


@pytest.mark.asyncio
async def test_network_error_is_wrapped():
    patcher, _ = _patch([httpx.ConnectError("nope")])
    with patcher:
        with pytest.raises(GpPackerError) as exc:
            await _client().get_build(12)
    assert "request failed" in str(exc.value)


# ---------- 状态归一 ----------


def test_build_status_and_terminal():
    assert build_status({"status": "SUCCEEDED"}) == "succeeded"
    assert build_status({}) == ""
    assert is_terminal({"status": "succeeded"}) is True
    assert is_terminal({"status": "failed"}) is True
    assert is_terminal({"status": "canceled"}) is True
    assert is_terminal({"status": "running"}) is False
