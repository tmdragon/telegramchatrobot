"""静态资源必须带 `Cache-Control: no-cache, must-revalidate`。

没有这个头时，新增或改名的 JS 模块会被浏览器旧缓存挡住：内联编辑 import 的
`vps-access.js` 取不到，整个页面的内联编辑都会失效，只能靠用户手动硬刷新。
"""
from __future__ import annotations

from unittest.mock import MagicMock

from fastapi.testclient import TestClient

from src.web.app import create_app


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
