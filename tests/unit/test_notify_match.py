"""项目匹配规则(/api/v1/notify/project 用的)单元测试。

对外契约：只按 project_id 匹配；包名不作为匹配依据。
"""
from __future__ import annotations

from src.models.project import Project
from src.web.notify_match import match_project


def _p(pid, pkg=None, name=None):
    return Project(project_id=pid, package_name=pkg, project_name=name)


PROJECTS = [
    _p("WW-001", "com.gggame.towerup", "塔防"),
    _p("GW-001", "com.gggame.racer", "赛车"),
    _p("WW-002", "com.gggame.puzzle", "拼图"),
]


def test_no_identifier_returns_no_identifier():
    r = match_project(PROJECTS)
    assert r.mode == "no_identifier"
    assert not r.found


def test_exact_project_id_match():
    r = match_project(PROJECTS, project_id="WW-001")
    assert r.found
    assert r.project.project_id == "WW-001"
    assert r.mode == "project_id_exact"


def test_project_id_match_is_case_insensitive_and_trimmed():
    r = match_project(PROJECTS, project_id="  ww-001 ")
    assert r.found
    assert r.project.project_id == "WW-001"


def test_package_name_alone_cannot_match():
    """包名不是匹配依据：只给包名 → 当作没给标识。"""
    r = match_project(PROJECTS, package_name="com.gggame.puzzle")
    assert not r.found
    assert r.mode == "no_identifier"


def test_fuzzy_project_id_multiple_matches_is_ambiguous():
    r = match_project(PROJECTS, project_id="WW-00")
    assert r.ambiguous
    assert r.candidates == ["WW-001", "WW-002"]


def test_fuzzy_unique_match_is_accepted():
    r = match_project(PROJECTS, project_id="GW-00")
    assert r.found
    assert r.project.project_id == "GW-001"
    assert r.mode == "project_id_fuzzy"


def test_fuzzy_does_not_match_package_name():
    """子串匹配只在项目编号里找，不会拿包名去凑。"""
    r = match_project(PROJECTS, project_id="puzzle")
    assert not r.found
    assert r.mode == "not_found"


def test_not_found():
    r = match_project(PROJECTS, project_id="ZZZ-999")
    assert not r.found
    assert r.mode == "not_found"


def test_conflicting_identifiers_return_conflict():
    """兼容字段 package_name 传了且与编号指向不同项目 → 409 冲突。"""
    r = match_project(PROJECTS, project_id="WW-001", package_name="com.gggame.puzzle")
    assert r.mode == "conflict"
    assert set(r.candidates) == {"WW-001", "WW-002"}


def test_consistent_identifiers_do_not_conflict():
    r = match_project(PROJECTS, project_id="WW-002", package_name="com.gggame.puzzle")
    assert r.found
    assert r.project.project_id == "WW-002"
