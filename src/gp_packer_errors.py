"""gp-packer-server 客户端的错误层级。

单独成模块是为了打破循环依赖：:mod:`src.gp_packer` 要混进
:class:`src.gp_packer_builds.BuildsMixin`，而构建模块又要抛同一套错误类。
两边都从这里 import，:mod:`src.gp_packer` 继续原样 re-export（老代码不用改）。
"""
from __future__ import annotations

from typing import Optional


class GpPackerError(Exception):
    """Base error."""

    def __init__(
        self,
        message: str,
        *,
        status: Optional[int] = None,
        detail: Optional[str] = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class GpPackerNotFound(GpPackerError):
    """404 - appid 不在 server 上（或该类型没有构建）。"""


class GpPackerAuthError(GpPackerError):
    """401/403/410 - token 问题（invalid / forbidden / expired / revoked）。"""


class GpPackerRateLimited(GpPackerError):
    """429 - rate limit hit。"""


class GpPackerConflict(GpPackerError):
    """409 - 同一 appid 已经有构建在跑，不能再发起。"""
