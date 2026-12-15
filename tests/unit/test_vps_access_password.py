"""访问密码字段的可用性判定。

2026-12-13 的 VPS-009：机器表里的访问密码是 ``<6位密码>链接状态：生效中``——粘贴分享内容时
把面板上的状态文字一起带进来了。worker 把它整段当密码敲进面板，面板不放行，任务白等两分钟
才以「没等到远程桌面」失败。这里锁住「判定 + 可执行提示」，并且**不回显密码本身**。
"""
import pytest

from src.web.vps_info import access_password_problem


@pytest.mark.parametrize("raw", ["555800", "SECRETPW", "a-b_c", "8YQ7nj"])
def test_clean_passwords_are_accepted(raw):
    assert access_password_problem(raw) is None


def test_empty_password_is_reported():
    assert access_password_problem("") == "是空的"
    assert access_password_problem("   ") == "是空的"
    assert access_password_problem(None) == "是空的"


def test_non_ascii_junk_is_reported_without_echoing_the_password():
    raw = "555800链接状态：生效中"
    problem = access_password_problem(raw)
    assert problem is not None
    assert "非 ASCII" in problem
    assert "555800" not in problem          # 不回显密码本身
    assert "链接状态" not in problem


def test_whitespace_separated_junk_is_reported():
    problem = access_password_problem("555800 ABC")
    assert problem is not None
    assert "空格" in problem
    assert "555800" not in problem
