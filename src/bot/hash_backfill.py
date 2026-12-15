"""hash 值自动补齐：从 gp-packer 取 ``properties.keyhash``，回写到项目表「hash值」列。

只做两件事（都只读/只写一列，不动其它列）：

1. :func:`fetch_keyhash` —— 向 gp-packer ``GET /api/v1/keys/<appid>/info`` 取
   ``properties`` 文本里的 ``keyhash``（旧字段名 ``hashKey`` 兜底）；appid 用
   :meth:`GpPackerClient.resolve_canonical_appid` 解析（大小写不敏感、容忍括号后缀）。
   口径与 ``src/web/routes/api.py`` 的 ``/refresh-hash`` 一致（那里注释写明
   "user 期望的 hash 是 properties 文本里的 keyhash 字段(base64),不是 jks_sha256"）。
   取到的值**原样**返回（只裁剪首尾空白，不做大小写/格式转换）。
   ``keyhash`` 缺失或为空 → 按「hash 获取失败」返回原因，**不退回 jks_sha256**。
2. :func:`write_hash_value` —— 把值写回「hash值」单元格（``SheetRepo.update_cell``
   写后重读校验）+ 同步 cache。已经有值就不重复写。
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

log = logging.getLogger(__name__)


def _err(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"


async def fetch_keyhash(client: Any, project_id: str) -> tuple[str, str]:
    """返回 ``(值, 失败原因)``；成功时失败原因为空串。

    失败原因覆盖：未配置 client / appid 解析报错 / 项目不在 server /
    /info 报错（超时、限流、认证）/ 返回里没有 properties.keyhash。
    """
    if client is None:
        return "", "gp-packer 未配置（没有 token）"
    try:
        canonical = await client.resolve_canonical_appid(project_id)
    except Exception as e:  # noqa: BLE001
        return "", f"appid 解析失败：{_err(e)}"
    if canonical is None:
        from src.gp_packer import appid_candidates
        return "", "项目不在 gp-packer server（试过：{}）".format(
            ", ".join(appid_candidates(project_id))
        )
    try:
        info = await client.get_info(canonical)
    except Exception as e:  # noqa: BLE001
        return "", f"取 /api/v1/keys/{canonical}/info 失败：{_err(e)}"

    keyhash = ""
    if isinstance(info, dict):
        from src.gp_packer import parse_properties
        props = parse_properties(info.get("properties", "") or "")
        # keyhash 优先，旧字段名 hashKey 兜底（与 api.py:377 同一口径）
        raw = props.get("keyhash") or props.get("hashKey") or ""
        # 原样写入：只裁剪首尾空白，不做大小写 / 格式转换
        keyhash = str(raw).strip()
    if not keyhash:
        return "", f"/api/v1/keys/{canonical}/info 返回里没有 properties.keyhash"
    return keyhash, ""


async def write_hash_value(
    project: Any, value: str, *, sheet_repo: Any = None, cache: Any = None,
) -> tuple[bool, str]:
    """把 hash 写回「hash值」列。返回 ``(是否写成功, 失败原因)``。

    - 表里没有「hash值」列 → False（不动其它列）
    - 已经有值 → True（不重复写）
    - 写失败 → False + 原因
    """
    target = None
    for sv in getattr(project, "sheets", None) or []:
        for f in getattr(sv, "fields", None) or []:
            if f.recognized_as == "hash_value":
                target = (sv, f)
                break
        if target is not None:
            break
    if target is None:
        return False, "项目表里没有「hash值」列"
    sv, field = target
    if str(field.value or "").strip():
        return True, ""  # 已经有值：不重复写
    if sheet_repo is None:
        return False, "sheet_repo 未配置"
    try:
        verified = await asyncio.to_thread(
            sheet_repo.update_cell,
            sv.spreadsheet_id, sv.sheet_name,
            field.row_index, field.column_index, value,
        )
    except Exception as e:  # noqa: BLE001
        return False, f"写表格失败：{_err(e)}"
    field.value = verified
    if cache is not None:
        try:
            cache.update_field_value(
                project.project_id, sv.spreadsheet_id, sv.sheet_name,
                field.row_index, field.column_index, verified,
            )
        except Exception:  # noqa: BLE001
            log.exception("hash 回写：cache 同步失败 (project=%s)", project.project_id)
    return True, ""
