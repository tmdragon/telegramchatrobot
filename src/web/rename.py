"""项目改号服务：校验 + 编排 + 内存态同步。

编号是全系统的身份主键，同时出现在：项目表/子表的编号列、对账表 B 列、
群映射表 A 列、SQLite 的多张表、以及内存里的 cache / refresher 快照。

改号的设计取舍：
- **改**：项目表、映射表、对账表、内存态 key
- **不改**：SQLite 里的历史记录（用户选择保持"不动 SQLite"）——
  代价是该项目的「停留时长」从 0 重新计时、播报去重对新编号失效一次，
  这两条会作为 warnings 返回给用户。

对表的具体操作（扫描 / 写 / 回滚）在 src/web/rename_plan.py。
"""
from __future__ import annotations

from typing import Any

from src.web.rename_plan import (
    assert_unique,
    rollback,
    scan_targets,
    target_dict,
    verify_mapping,
    write_target,
)
from src.web.rename_types import (
    RenameConflict,
    RenameError,
    RenameResult,
    RenameTarget,
    RenameWriteError,
)

# 编号最长多少字符（防止把自由文本塞进编号）
MAX_ID_LENGTH = 64

# 兼容旧引用：from src.web.rename import RenameError / RenameConflict / ...
__all__ = [
    "MAX_ID_LENGTH",
    "RenameConflict",
    "RenameError",
    "RenameResult",
    "RenameTarget",
    "RenameWriteError",
    "rename_project",
    "validate_new_id",
]


def validate_new_id(new_id: str, old_id: str) -> str:
    """校验并归一化新编号，返回去掉两端空白后的值。

    规则：
    - 非空
    - 不含任何空白字符（空格/制表符/换行）—— 编号会当 URL 路径段、
      MarkdownV2 code entity、SQLite 主键用
    - 长度 ≤ MAX_ID_LENGTH
    - 不等于旧编号

    Raises:
        RenameError: 任何一条不满足。
    """
    cleaned = (new_id or "").strip()
    if not cleaned:
        raise RenameError("新编号不能为空")
    if any(ch.isspace() for ch in cleaned):
        raise RenameError("新编号不能包含空白字符(空格/制表符/换行)")
    if len(cleaned) > MAX_ID_LENGTH:
        raise RenameError(f"新编号长度不能超过 {MAX_ID_LENGTH} 个字符")
    if cleaned == old_id:
        raise RenameError("新编号与当前编号相同")
    return cleaned


def rename_project(
    old_id: str,
    new_id: str,
    *,
    cfg: Any,
    sheet_repo: Any,
    mapping_repo: Any,
    cache: Any = None,
    refresher: Any = None,
) -> RenameResult:
    """把项目编号从 old_id 改成 new_id。

    流程：校验 → 唯一性检查 → 扫描目标 → 逐格写（失败回滚）→ 同步内存态。

    Raises:
        RenameError: 输入不合法 / 写表失败（已回滚）。
        RenameConflict: 新编号已被占用。
    """
    new_id = validate_new_id(new_id, old_id)
    assert_unique(new_id, cfg=cfg, sheet_repo=sheet_repo,
                  mapping_repo=mapping_repo, cache=cache)

    targets = scan_targets(old_id, cfg=cfg, sheet_repo=sheet_repo,
                           mapping_repo=mapping_repo)
    written: list[RenameTarget] = []
    try:
        for t in targets:
            write_target(t, old_id, new_id,
                         sheet_repo=sheet_repo, mapping_repo=mapping_repo)
            written.append(t)
        if any(t.kind == "mapping" for t in targets):
            verify_mapping(mapping_repo, old_id, new_id)
    except Exception as e:  # noqa: BLE001
        # written 里是"已经写成功"的目标 —— 回滚只动这些
        rollback(written, old_id, new_id,
                 sheet_repo=sheet_repo, mapping_repo=mapping_repo)
        raise RenameWriteError(f"写入失败,已回滚: {e}") from e

    _sync_memory(cache, refresher, old_id, new_id)

    return RenameResult(
        old_project_id=old_id,
        new_project_id=new_id,
        updated=[target_dict(t) for t in written],
        warnings=_warnings(old_id, new_id),
    )


def _sync_memory(cache, refresher, old_id: str, new_id: str) -> None:
    """同步 cache / refresher 里的 key。

    不同步 refresher._previous 的话，下次 refresh 会把新编号当成"新出现的
    项目"→ 视为状态变化 → 多播报一次。
    """
    if cache is not None:
        cache.rename_key(old_id, new_id)
    if refresher is not None:
        refresher.rename_key(old_id, new_id)


def _warnings(old_id: str, new_id: str) -> list[str]:
    """改号后需要告知用户的影响（SQLite 不迁移带来的副作用 + 平台切换）。"""
    out = [
        "SQLite 里的历史记录没有跟着迁移:该项目的「停留时长」从 0 重新开始计时",
        "广播历史没有跟着迁移:下一次状态变化可能多播报一次",
    ]
    old_ios = "IOS" in old_id
    new_ios = "IOS" in new_id
    if old_ios != new_ios:
        old_platform = "iOS" if old_ios else "GP"
        new_platform = "iOS" if new_ios else "GP"
        out.append(
            f"编号里的 'IOS' 标记变了,平台从 {old_platform} 切换为 {new_platform},"
            "商店上架监测的检查方式随之改变"
        )
    return out
