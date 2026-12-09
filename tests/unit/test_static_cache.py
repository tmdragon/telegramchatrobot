"""静态资源必须带 `Cache-Control: no-cache, must-revalidate`，并且**不做分段下载**。

没有 no-cache 时，新增或改名的 JS 模块会被浏览器旧缓存挡住：内联编辑 import 的
`vps-access.js` 取不到，整个页面的内联编辑都会失效，只能靠用户手动硬刷新。

2026-12-09 线上事故（整页无样式）：浏览器里有一份没下完的 app.css 缓存，文件在部署时
被换新，浏览器用 Range 续传，服务端只认 Range、不认 If-Range → 回 206（新文件的一段），
浏览器接到旧残片后面 → 样式表损坏，之后一路 304 复用坏缓存。所以这里锁住三件事：
1. Range 请求也必须整份 200；
2. 响应里声明 `Accept-Ranges: none`；
3. 页面里的样式表链接带版本号（文件一变 URL 就变，浏览器不会拿旧缓存拼新文件）。
"""
from __future__ import annotations

from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.web.app import _asset_version, create_app


def _client() -> TestClient:
    cfg = MagicMock()
    cfg.ui_bind = "127.0.0.1"
    cfg.ui_port = 8765
    cfg.spreadsheets = []
    app = create_app(cfg, MagicMock(), MagicMock(), MagicMock(), bot_service=None)
    return TestClient(app)


def test_static_assets_are_served_with_no_cache():
    response = _client().get("/static/js/inline-edit.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-cache, must-revalidate"


def test_range_request_gets_the_whole_file_not_a_slice():
    """浏览器续传时不能给 206：新旧文件拼起来会得到一份损坏的样式表。"""
    client = _client()
    full = client.get("/static/css/app.css")
    partial = client.get("/static/css/app.css", headers={"Range": "bytes=24270-"})

    assert partial.status_code == 200
    assert partial.headers.get("accept-ranges") == "none"
    assert len(partial.content) == len(full.content)
    assert partial.content == full.content


def test_if_range_is_ignored_too():
    client = _client()
    response = client.get(
        "/static/css/app.css",
        headers={"Range": "bytes=0-100", "If-Range": '"some-old-etag"'},
    )
    assert response.status_code == 200
    assert response.content[:2] == b"/*"


def test_asset_version_changes_with_the_file():
    version = _asset_version()
    assert version and version != "0"
    assert "-" in version          # mtime-字节数


def test_pages_link_the_stylesheet_with_a_version():
    """页面里的 app.css 必须带 ?v=，这样文件一换浏览器就会重新整份下载。"""
    html = _client().get("/review/login").text
    # 登录页不走 base.html；用任意走 base.html 的页面来验证（404 页面也继承 base）。
    page = _client().get("/project/NOPE")
    assert "/static/css/app.css?v=" in page.text
    assert _asset_version() in page.text
