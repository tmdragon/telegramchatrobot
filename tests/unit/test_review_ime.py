"""输入法前置检查的命令构造与判定口径。

重点锁三件事：
1. **检查命令绝不改任何东西**（没有 ``Set-WinUserLanguageList``）；
2. 移除命令必须收敛成 ``en-US``，且移除后再查一遍列表回传；
3. 命令里每一个字符都能被 :func:`src.review.typing.key_for` 认出来——认不出来的字符会
   退回 ``keyboard.type()``，而网页远程桌面不转发它的 Shift 修饰，等于白敲。
"""
import pytest

from src.review.ime import (
    ENGLISH_ONLY,
    check_command,
    has_chinese,
    parse_langs,
    remove_command,
)
from src.review.typing import key_for
from src.review.vps_report import KIND_IME_CHECK, KIND_IME_REMOVE, mint_token

SECRET = "s" * 32
TASK_ID = "281f4c59-1431-464f-8805-2d230801a721"
BASE = "https://gplove.me"


def _check() -> str:
    token = mint_token(SECRET, TASK_ID, KIND_IME_CHECK)
    return check_command(token=token, url=f"{BASE}/api/review/vps-ime-check/{TASK_ID}")


def _remove() -> str:
    token = mint_token(SECRET, TASK_ID, KIND_IME_REMOVE)
    return remove_command(token=token, url=f"{BASE}/api/review/vps-ime-remove/{TASK_ID}")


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


def test_check_command_is_read_only():
    command = _check()
    assert "Get-WinUserLanguageList" in command
    assert "Set-WinUserLanguageList" not in command
    assert "-d ('langs='+$l)" in command


def test_remove_command_keeps_english_only():
    command = _remove()
    assert f"Set-WinUserLanguageList -LanguageList {ENGLISH_ONLY} -Force" in command
    # 移除后必须再查一遍并回传，否则没法确认真的删掉了。
    assert command.index("Set-WinUserLanguageList") < command.index("Get-WinUserLanguageList")
    assert "-d 'removed=1'" in command


def test_both_commands_report_failure_instead_of_hanging():
    assert "-d 'error=ime_check_failed'" in _check()
    assert "-d 'error=ime_remove_failed'" in _remove()


def test_commands_are_single_line_ascii():
    for command in (_check(), _remove()):
        assert "\n" not in command
        assert command.isascii()


@pytest.mark.parametrize("command", [_check(), _remove()])
def test_every_character_is_typeable_without_keyboard_type(command):
    """认不出来的字符会退回 ``keyboard.type()``——那正是 Shift 丢失的元凶。"""
    unknown = [ch for ch in command if key_for(ch)[0] is None]
    assert unknown == []
