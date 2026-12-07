"""通知接口的项目匹配规则。

对外契约：**只按 project_id 匹配**。
包名、广告信息都不需要对方传 —— 后台按项目编号在项目列表里定位到项目后，
包名和 AD 信息都从后台表里取。

匹配顺序（越确定越优先）：
1. project_id 精确匹配（trim + 忽略大小写）
2. project_id 子串匹配（唯一命中才接受）

模糊命中多个 → ambiguous（返回候选，不擅自挑一个）。
对方多传了 package_name 时，只做一致性交叉校验：
两个标识精确命中了不同项目 → conflict（数据不一致，宁可报错也不发错群）。
"""
from __future__ import annotations

from typing import Optional

from src.models.project import Project


class MatchResult:
    """匹配结果。

    Attributes:
        project: 命中的项目；没命中是 None。
        mode: 命中方式（project_id_exact / project_id_fuzzy / ...）。
        candidates: 模糊匹配命中的多个候选编号（ambiguous 时非空）。
    """

    def __init__(
        self,
        project: Optional[Project] = None,
        mode: str = "not_found",
        candidates: Optional[list[str]] = None,
    ) -> None:
        self.project = project
        self.mode = mode
        self.candidates = candidates or []

    @property
    def found(self) -> bool:
        return self.project is not None

    @property
    def ambiguous(self) -> bool:
        return len(self.candidates) > 1


def _norm(value: Optional[str]) -> str:
    return (value or "").strip().casefold()


def _exact_by_project_id(projects: list[Project], query: str) -> Optional[Project]:
    q = _norm(query)
    if not q:
        return None
    return next((p for p in projects if _norm(p.project_id) == q), None)


def _exact_by_package(projects: list[Project], query: str) -> Optional[Project]:
    """只用于一致性交叉校验，不作为匹配依据。"""
    q = _norm(query)
    if not q:
        return None
    return next((p for p in projects if _norm(p.package_name) == q), None)


def _fuzzy_by_project_id(projects: list[Project], query: str) -> list[Project]:
    """项目编号子串命中（唯一命中才接受）。"""
    q = _norm(query)
    if not q:
        return []
    return sorted(
        (p for p in projects if q in _norm(p.project_id)),
        key=lambda p: p.project_id,
    )


def match_project(
    projects: list[Project],
    *,
    project_id: Optional[str] = None,
    package_name: Optional[str] = None,
) -> MatchResult:
    """在项目列表里定位调用方指的那个项目。

    Args:
        projects: 后台项目列表。
        project_id: 项目编号（必填，唯一标识）。
        package_name: 兼容字段 —— 对方不需要传；传了只做一致性交叉校验。
    """
    if not (project_id or "").strip():
        return MatchResult(mode="no_identifier")

    # 两个标识都给了，且精确命中不同项目 → 数据不一致
    if package_name:
        by_pid = _exact_by_project_id(projects, project_id)
        by_pkg = _exact_by_package(projects, package_name)
        if by_pid is not None and by_pkg is not None and by_pid.project_id != by_pkg.project_id:
            return MatchResult(
                mode="conflict",
                candidates=[by_pid.project_id, by_pkg.project_id],
            )

    hit = _exact_by_project_id(projects, project_id)
    if hit is not None:
        return MatchResult(project=hit, mode="project_id_exact")

    hits = _fuzzy_by_project_id(projects, project_id)
    if len(hits) == 1:
        return MatchResult(project=hits[0], mode="project_id_fuzzy")
    if len(hits) > 1:
        return MatchResult(mode="ambiguous", candidates=[p.project_id for p in hits])

    return MatchResult(mode="not_found")
