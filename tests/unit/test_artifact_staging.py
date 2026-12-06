"""产物落地的 VPS 拉取客户端：模板渲染、令牌不外泄、sha256 校验。"""
from __future__ import annotations

from unittest.mock import MagicMock

import httpx
import pytest

from src.web.artifact_staging import (
    ArtifactStagingConfig,
    ArtifactStagingError,
    build_pull_request,
    normalize_sha256,
    render_header_template,
    render_url_template,
    trigger_vps_pull,
)

TOKEN = "tok-SECRET"
ARTIFACT_URL = "https://artifacts.invalid/PRJ-001/app.aab?sig=abc&exp=1"
BASE = "https://vps-001.invalid/files"
EXPECTED = "a" * 64


def _config(**overrides) -> ArtifactStagingConfig:
    base = dict(
        token=TOKEN,
        pull_url_template="{base}/pull?url={url}&sha256={sha256}&filename={filename}",
        pull_method="GET",
        timeout_seconds=5,
        auth_header="",
        target_filename="latest.aab",
        sha256_field="sha256",
    )
    base.update(overrides)
    return ArtifactStagingConfig(**base)


def _client(handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


# ---------- 纯函数 ----------

def test_normalize_sha256_accepts_colon_upper_and_spaces():
    raw = "B5:96:58:56:34:46:CE:B9:5F:8D:41:27:E3:D2:04:AF:0A:0D:3D:9E:98:95:B2:DB:2E:72:0F:88:1F:A6:E4:F9"
    assert normalize_sha256(raw) == raw.replace(":", "").lower()
    assert normalize_sha256(" " + "A" * 64 + " ") == "a" * 64


def test_normalize_sha256_rejects_wrong_length_and_garbage():
    assert normalize_sha256(None) is None
    assert normalize_sha256("") is None
    assert normalize_sha256("abc") is None
    assert normalize_sha256("z" * 64) is None


def test_render_url_template_encodes_values():
    rendered = render_url_template("{base}/pull?url={url}", {"base": BASE, "url": ARTIFACT_URL})
    # 链接里的 & ? 必须被编码，否则会把模板的 query 结构拆掉。
    assert "sig%3Dabc%26exp%3D1" in rendered
    assert rendered.startswith(BASE + "/pull?url=")


def test_render_header_template_rejects_newlines():
    with pytest.raises(ArtifactStagingError):
        render_header_template("Authorization: Bearer {token}", {"token": "a\r\nX-Evil: 1"})


def test_build_pull_request_rejects_non_http_urls():
    with pytest.raises(ArtifactStagingError):
        build_pull_request(_config(), base_url="ftp://vps.invalid", artifact_url=ARTIFACT_URL)
    with pytest.raises(ArtifactStagingError):
        build_pull_request(_config(), base_url=BASE, artifact_url="file:///etc/passwd")


def test_build_pull_request_puts_token_in_auth_header_only_when_configured():
    _, target, headers = build_pull_request(
        _config(auth_header="Authorization: Bearer {token}"),
        base_url=BASE,
        artifact_url=ARTIFACT_URL,
        expected_sha256=EXPECTED,
    )
    assert headers == {"Authorization": f"Bearer {TOKEN}"}
    # 模板里没有 {token}，令牌不该出现在 URL 里。
    assert TOKEN not in target
    assert f"sha256={EXPECTED}" in target


def test_from_app_config_returns_none_without_token_or_template():
    cfg = MagicMock()
    cfg.artifact_download_token = ""
    cfg.artifact_pull_url_template = "{base}/pull"
    assert ArtifactStagingConfig.from_app_config(cfg) is None

    cfg.artifact_download_token = TOKEN
    cfg.artifact_pull_url_template = "   "
    assert ArtifactStagingConfig.from_app_config(cfg) is None


# ---------- 拉取 ----------

@pytest.mark.asyncio
async def test_pull_success_verifies_sha256():
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        return httpx.Response(200, json={"sha256": EXPECTED.upper()})

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(auth_header="Authorization: Bearer {token}"),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=EXPECTED,
            client=client,
        )

    assert result.ok is True
    assert result.verified is True
    assert result.sha256 == EXPECTED
    assert seen["headers"]["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.asyncio
async def test_pull_fails_when_sha256_mismatch():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"sha256": "b" * 64})

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=EXPECTED,
            client=client,
        )

    assert result.ok is False
    assert result.sha256 == "b" * 64
    assert "does not match" in (result.error or "")


@pytest.mark.asyncio
async def test_pull_fails_when_response_has_no_sha256_field():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=EXPECTED,
            client=client,
        )

    assert result.ok is False
    assert "no valid sha256" in (result.error or "")


@pytest.mark.asyncio
async def test_pull_without_expected_hash_is_not_verified():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"sha256": EXPECTED})

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=None,
            client=client,
        )

    assert result.ok is True
    assert result.verified is False
    assert result.sha256 == EXPECTED


@pytest.mark.asyncio
async def test_pull_reports_http_status_without_leaking_token():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(502, text="upstream boom")

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(pull_url_template="{base}/pull?url={url}&token={token}"),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=EXPECTED,
            client=client,
        )

    assert result.ok is False
    assert result.http_status == 502
    assert "502" in (result.error or "")
    assert TOKEN not in (result.error or "")


@pytest.mark.asyncio
async def test_pull_network_error_does_not_leak_url_or_token():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused to " + str(request.url))

    async with _client(handler) as client:
        result = await trigger_vps_pull(
            _config(pull_url_template="{base}/pull?url={url}&token={token}"),
            base_url=BASE,
            artifact_url=ARTIFACT_URL,
            expected_sha256=EXPECTED,
            client=client,
        )

    assert result.ok is False
    assert result.error == "vps pull request failed: ConnectError"
    assert TOKEN not in (result.error or "")
    assert ARTIFACT_URL not in (result.error or "")
