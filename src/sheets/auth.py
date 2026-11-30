"""Google Sheets 认证。

使用服务账号 JSON（gcp-sa.json），返回 gspread.Client。
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

import gspread
from gspread.exceptions import APIError
from gspread.http_client import HTTPClient
from google.oauth2.service_account import Credentials

log = logging.getLogger(__name__)

# 需要的 OAuth scopes（只读 + 读写 sheet）
SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive.readonly",
]


class QuotaRetryHTTPClient(HTTPClient):
    """遇到 429（Sheets 写配额用尽）时退避重试。

    **只重试 429**：429 表示请求被服务端拒了、**没有执行** → 重试安全。
    5xx / 超时不能重试 —— 那时请求可能已经在服务端执行了，重试 append
    会写出重复行（映射表会多出重复的关联记录）。

    gspread 自带的 BackOffHTTPClient 连 5xx 也重试，对本项目不安全。
    """

    # 最多试几次（含第一次）
    MAX_ATTEMPTS = 4
    # 退避基数秒：5 → 10 → 20
    BASE_DELAY = 5.0

    def request(self, *args, **kwargs):
        attempt = 0
        while True:
            try:
                return super().request(*args, **kwargs)
            except APIError as e:
                if e.code != 429 or attempt >= self.MAX_ATTEMPTS - 1:
                    raise
                delay = self.BASE_DELAY * (2 ** attempt)
                log.warning(
                    "Sheets 写配额用尽(429),%.1fs 后重试(%d/%d)",
                    delay, attempt + 1, self.MAX_ATTEMPTS,
                )
                time.sleep(delay)
                attempt += 1


def make_gspread_client(credentials_json_path: Path) -> gspread.Client:
    """从服务账号 JSON 创建 gspread client。

    用 QuotaRetryHTTPClient：默认客户端一撞 429 就整个请求失败，
    配额是每分钟 60 次写请求，很容易被批量写操作打满。
    """
    creds = Credentials.from_service_account_file(
        str(credentials_json_path),
        scopes=SCOPES,
    )
    return gspread.authorize(creds, http_client=QuotaRetryHTTPClient)
