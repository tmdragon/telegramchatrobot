"""通知接口的项目匹配规则。

外部服务器给的标识不一定准，所以按"越确定越优先"的顺序试：

1. project_id 精确匹配（trim + 忽略大小写）
2. package_name 精确匹配（trim + 忽略大小写）
3. project_id 子串匹配（唯一命中才接受）
4. package_name 子串匹配（唯一命中才接受）

模糊命中多个 → ambiguous（返回候选，不擅自挑一个）。
两个标识精确命中了不同项目 → conflict（数据不一致，宁可报错也不发错群）。
"""
from __future__ import annotations

from typing import Optional

from src.models.project import Project


class MatchResult:
    """匹配结果。

    Attributes:
        project: 命中的项目；没命中是 None。
        mode: 命中方式（project_id_exact / package_name_exact / ...）。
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
    q = _norm(query)
    if not q:
        return None
    return next((p for p in projects if _norm(p.package_name) == q), None)


def _fuzzy(projects: list[Project], query: str, attr: str) -> list[tuple[Project, str]]:
    """子串命中 (项目, 命中字段)。

    命中字段有两个：查询串可能是编号也可能是包名，调用方给不准时
    两种都试。返回值带上命中的是哪个字段，便于响应里回显匹配依据。
    """
    q = _norm(query)
    if not q:
        return []
    out: list[tuple[Project, str]] = []
    for p in projects:
        if q in _norm(p.project_id):
            out.append((p, "project_id"))
        elif q in _norm(p.package_name):
            out.append((p, "package_name"))
    return sorted(out, key=lambda item: item[0].project_id)


def match_project(
    projects: list[Project],
    *,
    project_id: Optional[str] = None,
    package_name: Optional[str] = None,
) -> MatchResult:
    """在项目列表里定位调用方指的那个项目。"""
    if not project_id and not package_name:
        return MatchResult(mode="no_identifier")

    # 两个标识都给了，且精确命中不同项目 → 数据不一致
    if project_id and package_name:
        by_pid = _exact_by_project_id(projects, project_id)
        by_pkg = _exact_by_package(projects, package_name)
        if by_pid is not None and by_pkg is not None and by_pid.project_id != by_pkg.project_id:
            return MatchResult(
                mode="conflict",
                candidates=[by_pid.project_id, by_pkg.project_id],
            )

    if project_id:
        hit = _exact_by_project_id(projects, project_id)
        if hit is not None:
            return MatchResult(project=hit, mode="project_id_exact")

    if package_name:
        hit = _exact_by_package(projects, package_name)
        if hit is not None:
            return MatchResult(project=hit, mode="package_name_exact")

    if project_id:
        hits = _fuzzy(projects, project_id, "project_id")
        if len(hits) == 1:
            return MatchResult(project=hits[0][0], mode=f"{hits[0][1]}_fuzzy")
        if len(hits) > 1:
            return MatchResult(
                mode="ambiguous", candidates=[p.project_id for p, _ in hits]
            )

    if package_name:
        hits = _fuzzy(projects, package_name, "package_name")
        if len(hits) == 1:
            return MatchResult(project=hits[0][0], mode=f"{hits[0][1]}_fuzzy")
        if len(hits) > 1:
            return MatchResult(
                mode="ambiguous", candidates=[p.project_id for p, _ in hits]
            )

    return MatchResult(mode="not_found")
