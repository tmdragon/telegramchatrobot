"""构建成功后取权威下载地址，并跟构建结果交叉核对。

从 :mod:`src.review.build` 拆出来：取链接是「终态之后」的一步，跟发起/轮询不是一件事。

下载链接（带签名、等同凭据）**不落库**：每次续跑现取现用，
校验也以这一次返回的 size / sha256 为准。
"""
from __future__ import annotations

import json

from src.gp_packer_errors import GpPackerAuthError, GpPackerError, GpPackerNotFound
from src.models.review import ReviewBuild

# 链接缺任何一个字段都没法在 VPS 上校验，判失败而不是猜。
_REQUIRED_KEYS = ("url", "filename", "size", "sha256")


class LinkError(Exception):
    """取权威链接失败。**消息里不许带下载链接本身。**"""


async def fetch_authoritative_link(gp_packer, row: ReviewBuild) -> dict:
    """succeeded 之后取 ``GET /api/v1/public-link/<appid>?type=aab``。"""
    if row.status != "succeeded":
        raise LinkError(f"构建没有成功（{row.status}）")
    try:
        link = await gp_packer.get_public_link(row.appid, type_=row.build_type)
    except GpPackerNotFound as exc:
        raise LinkError(
            "构建报成功，但 public-link 找不到该类型的产物（对方可能还没登记）"
        ) from exc
    except GpPackerAuthError as exc:
        raise LinkError(
            f"取下载链接被拒（HTTP {exc.status}）：token 可能没有 files 授权"
        ) from exc
    except GpPackerError as exc:
        raise LinkError(f"取下载链接失败：{exc}") from exc

    for key in _REQUIRED_KEYS:
        if not link.get(key):
            raise LinkError(f"下载链接缺少 {key}")
    _cross_check_artifacts(row, link)
    return link


def _cross_check_artifacts(row: ReviewBuild, link: dict) -> None:
    """构建结果里报的产物必须就是链接解析到的那一个。

    对方老 worker 上报的 artifacts 可能是空列表——那就跳过，不做无谓拦截。
    """
    try:
        artifacts = json.loads(row.artifacts or "[]")
    except ValueError:
        return
    if not isinstance(artifacts, list) or not artifacts:
        return
    names = {
        str(item.get("filename"))
        for item in artifacts
        if isinstance(item, dict) and item.get("filename")
    }
    if names and str(link.get("filename")) not in names:
        raise LinkError("下载链接指向的产物与本次构建结果不一致（可能已有更新的构建）")
