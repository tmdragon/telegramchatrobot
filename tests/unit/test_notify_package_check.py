"""包名一致性校验的纯逻辑测试（通知接口）。

覆盖：只裁剪首尾空白、按原样（区分大小写）比较、四种结果状态。
"""
from __future__ import annotations

from src.web.notify_package_check import (
    MATCH,
    MISMATCH,
    SKIPPED,
    UNVERIFIABLE,
    check_package_name,
)


def test_equal_package_name_is_match():
    r = check_package_name("com.gggame.towerup", "com.gggame.towerup")
    assert r.status == MATCH
    assert r.passed is True
    assert r.expected == "com.gggame.towerup"
    assert r.actual == "com.gggame.towerup"


def test_surrounding_whitespace_is_trimmed():
    r = check_package_name("  com.gggame.towerup\n", " com.gggame.towerup  ")
    assert r.status == MATCH


def test_different_package_name_is_mismatch():
    r = check_package_name("com.other.app", "com.gggame.towerup")
    assert r.status == MISMATCH
    assert r.passed is False
    assert r.expected == "com.gggame.towerup"
    assert r.actual == "com.other.app"


def test_case_difference_is_a_mismatch():
    """包名按原样比较：Android 包名区分大小写，不放宽。"""
    r = check_package_name("com.GGGame.TowerUp", "com.gggame.towerup")
    assert r.status == MISMATCH


def test_missing_request_package_name_is_skipped():
    assert check_package_name(None, "com.gggame.towerup").status == SKIPPED
    assert check_package_name("", "com.gggame.towerup").status == SKIPPED
    assert check_package_name("   ", "com.gggame.towerup").status == SKIPPED


def test_missing_project_package_name_is_unverifiable():
    """后台没登记包名 → 无从校验，不猜。"""
    assert check_package_name("com.x.y", None).status == UNVERIFIABLE
    assert check_package_name("com.x.y", "  ").status == UNVERIFIABLE


def test_both_missing_is_skipped():
    """两边都没有 → 先按「对方没传」处理（skipped），不拦。"""
    assert check_package_name(None, None).status == SKIPPED


def test_no_rule_based_guessing_from_project_id():
    """不拿项目编号拼包名：编号里出现的片段不算包名。"""
    r = check_package_name("WW-001", "com.gggame.towerup")
    assert r.status == MISMATCH
