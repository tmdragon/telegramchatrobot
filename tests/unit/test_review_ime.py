"""输入法前置检查的命令构造与判定口径。

重点锁四件事：
1. **检查命令绝不改任何东西**（没有 ``Set-WinUserLanguageList``）；
2. 移除命令必须收敛成 ``en-US``；
3. 判定口径两条都要有：语言列表里的 ``zh*`` **和** 输入法 TIP 里的中文布局编号
   （第三方输入法挂在语言项下时靠这一条抓到）；
4. 命令里每一个字符都能被 :func:`src.review.typing.key_for` 认出来——认不出来的字符会
   退回 ``keyboard.type()``，而网页远程桌面不转发它的 Shift 修饰，等于白敲。
"""
import pytest

from src.review.ime import (
    ENGLISH_ONLY,
    check_command,
    has_chinese,
    has_chinese_ime,
    has_chinese_tips,
    parse_langs,
    parse_tips,
    remove_command,
)
from src.review.typing import key_for
from src.review.vps_report import KIND_IME_CHECK, KIND_IME_REMOVE, mint_token

SECRET = "s" * 32
TASK_ID = "281f4c59-1431-464f-8805-2d230801a721"
BASE = "https://gplove.me"
CHECK_URL = f"{BASE}/api/review/vps-ime-check/{TASK_ID}"
REMOVE_URL = f"{BASE}/api/review/vps-ime-remove/{TASK_ID}"


def _check() -> str:
    return check_command(token=mint_token(SECRET, TASK_ID, KIND_IME_CHECK), url=CHECK_URL)


def _remove() -> str:
    return remove_command(token=mint_token(SECRET, TASK_ID, KIND_IME_REMOVE), url=REMOVE_URL)


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("en-US", ["en-US"]),
        ("zh-CN,en-US", ["zh-CN", "en-US"]),
        (" zh-CN , en-US ", ["zh-CN", "en-US"]),
        ("", []),
        (None, []),
    ],
)
def test_parse_langs(raw, expected):
    assert parse_langs(raw) == expected


def test_parse_tips():
    assert parse_tips("0804:00000409,E0200804") == ["0804:00000409", "E0200804"]
    assert parse_tips("") == []


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("en-US", False),
        ("en-US,ja-JP", False),
        ("zh-CN,en-US", True),
        ("en-US,zh-Hans-CN", True),
        ("ZH-cn", True),
        ("zh-TW", True),
        ("", False),
    ],
)
def test_has_chinese(raw, expected):
    assert has_chinese(raw) is expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("0804:00000409", True),          # 微软拼音
        ("E0200804", True),               # 搜狗：第三方输入法挂在语言项下
        ("0404:00000409", True),          # 繁中（台湾）
        ("0C04:00000409", True),
        ("00000409", False),              # 美式键盘
        ("0411:00000411", False),         # 日文
        ("", False),
    ],
)
def test_has_chinese_tips(raw, expected):
    assert has_chinese_tips(raw) is expected


def test_third_party_ime_is_caught_even_when_language_list_is_english():
    """第三方输入法不在语言列表里，但它的 TIP 挂在语言项下——这一条必须抓到。"""
    assert has_chinese("en-US") is False
    assert has_chinese_ime("en-US", "E0200804") is True


def test_check_command_is_read_only():
    command = _check()
    assert "Get-WinUserLanguageList" in command
    assert "Set-WinUserLanguageList" not in command
    assert "'langs='+$l" in command
    assert "'&tips='+$t" in command


def test_remove_command_keeps_english_only():
    command = _remove()
    assert f"Set-WinUserLanguageList -LanguageList {ENGLISH_ONLY} -Force" in command
    assert command.index("Set-WinUserLanguageList") < command.index("Get-WinUserLanguageList")
    assert "'&removed=1'" in command


def test_link_and_token_appear_only_once():
    """链接和令牌各只写一次：命令更短，敲进 VPS 的时间更短，被吞字符的机会更少。"""
    for command, url in ((_check(), CHECK_URL), (_remove(), REMOVE_URL)):
        assert command.count(url) == 1
        assert command.count("X-Vps-Report-Token:") == 1


def test_both_commands_report_failure_instead_of_hanging():
    assert "error=ime_check_failed" in _check()
    assert "error=ime_remove_failed" in _remove()


def test_commands_are_single_line_ascii():
    for command in (_check(), _remove()):
        assert "\n" not in command
        assert command.isascii()


@pytest.mark.parametrize("command", [_check(), _remove()])
def test_every_character_is_typeable_without_keyboard_type(command):
    """认不出来的字符会退回 ``keyboard.type()``——那正是 Shift 丢失的元凶。"""
    assert [ch for ch in command if key_for(ch)[0] is None] == []
