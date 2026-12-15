"""VpsOps 的输入法前置检查：没有中文就什么都不改；有就移除并**独立复核**；失败必须显式报错。

「有中文输入法 → 移除」这条路径在这里用假回执覆盖——**不为了验证去真删任何机器的输入法**。
"""
import re
from types import SimpleNamespace

import pytest

import src.review.vps_ops as vps_ops
from src.review.vps_ops import VpsError, VpsOps
from src.review.vps_report import ReportRegistry

TASK_ID = "task-1"
SECRET = "s" * 32
_KIND_RE = re.compile(r"/api/review/vps-([a-z-]+)/")


class FakeDesktop:
    """只实现 ``type_command`` / ``press`` / ``ensure_console``。

    回车时按脚本把下一条回执投进 registry——和真实链路一样，走的是 ``type_command``
    （它内部转发到 ``type_text``），**没有任何 ``keyboard.type`` 的入口**。
    """

    def __init__(self, registry, responses):
        self._registry = registry
        self._responses = list(responses)
        self._armed = False
        self.commands: list[str] = []
        self.delays: list[int] = []
        self.keys: list[str] = []

    async def ensure_console(self):
        return SimpleNamespace(navy_ratio=0.2, rect=(0, 0, 1, 1), console_point=(1, 1))

    async def type_command(self, text, delay=120):
        self.commands.append(text)
        self.delays.append(delay)
        self._armed = True

    async def press(self, key):
        self.keys.append(key)
        # focus_console 自己也会按 Esc + Enter 清残留；只有「敲过命令之后的那次回车」
        # 才算执行命令，否则会把回执错投给一条还没敲的命令。
        if key != "Enter" or not self._armed or not self._responses:
            return
        self._armed = False
        payload = self._responses.pop(0)
        if payload is None:
            return
        kind = _KIND_RE.search(self.commands[-1]).group(1)
        self._registry.deliver(TASK_ID, kind, payload)


async def _no_sleep(_seconds):
    return None


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    """超时调到 10ms；重试之间的等待换成空操作。

    只替换 ``vps_ops`` 模块自己的 ``asyncio`` 引用，不动全局 asyncio——否则
    ``ReportRegistry.wait`` 里的 ``asyncio.wait_for`` 会被一起改掉。
    """
    monkeypatch.setattr(vps_ops, "IME_TIMEOUT", 0.01)
    monkeypatch.setattr(vps_ops, "asyncio", SimpleNamespace(sleep=_no_sleep))


def _run(responses):
    registry = ReportRegistry()
    desktop = FakeDesktop(registry, responses)
    ops = VpsOps(registry=registry, secret=SECRET, callback_base="https://gplove.me")
    return ops, desktop


@pytest.mark.asyncio
async def test_no_chinese_ime_changes_nothing():
    ops, desktop = _run([{"langs": "en-US", "tips": "00000409"}])
    result = await ops.ensure_english_ime(desktop, TASK_ID)

    assert result["changed"] is False
    assert result["langs"] == "en-US"
    # 只敲了一条只读命令；没有移除命令，也没有 Ctrl+Space。
    assert len(desktop.commands) == 1
    assert "Set-WinUserLanguageList" not in desktop.commands[0]
    assert "Control+Space" not in desktop.keys


@pytest.mark.asyncio
async def test_chinese_language_is_removed_then_independently_rechecked():
    """移除后**另外再敲一次只读检查**复核，不采信移除命令自己的回报。"""
    ops, desktop = _run([
        {"langs": "zh-Hans-CN", "tips": "0804:00000409"},
        {"langs": "en-US", "tips": "00000409", "removed": "1"},
        {"langs": "en-US", "tips": "00000409"},
    ])
    result = await ops.ensure_english_ime(desktop, TASK_ID)

    assert result["changed"] is True
    assert result["before"] == "zh-Hans-CN"
    assert result["langs"] == "en-US"
    assert len(desktop.commands) == 3
    assert "Set-WinUserLanguageList" not in desktop.commands[0]
    assert f"Set-WinUserLanguageList -LanguageList en-US -Force" in desktop.commands[1]
    assert "Set-WinUserLanguageList" not in desktop.commands[2]   # 复核是只读的
    assert "/api/review/vps-ime-check/" in desktop.commands[2]


@pytest.mark.asyncio
async def test_third_party_ime_in_tips_is_removed():
    """语言列表是纯英文，但 TIP 里挂着第三方输入法——同样要移除。"""
    ops, desktop = _run([
        {"langs": "en-US", "tips": "E0200804"},
        {"langs": "en-US", "tips": "00000409", "removed": "1"},
        {"langs": "en-US", "tips": "00000409"},
    ])
    result = await ops.ensure_english_ime(desktop, TASK_ID)
    assert result["changed"] is True
    assert result["before_tips"] == "E0200804"


@pytest.mark.asyncio
async def test_removal_that_leaves_chinese_behind_fails_loudly():
    ops, desktop = _run([
        {"langs": "zh-CN,en-US", "tips": "0804:00000409"},
        {"langs": "zh-CN,en-US", "tips": "0804:00000409", "removed": "1"},
        {"langs": "zh-CN,en-US", "tips": "0804:00000409"},     # 复核仍发现中文
    ])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    assert "复核仍发现中文" in str(exc.value)


@pytest.mark.asyncio
async def test_vps_reported_check_error_stops_before_removing():
    ops, desktop = _run([{"error": "ime_check_failed"}])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    assert "ime_check_failed" in str(exc.value)
    assert len(desktop.commands) == 1
    assert "Set-WinUserLanguageList" not in desktop.commands[0]


@pytest.mark.asyncio
async def test_vps_reported_remove_error_fails_loudly():
    ops, desktop = _run([
        {"langs": "zh-CN"},
        {"error": "ime_remove_failed"},
    ])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    assert "ime_remove_failed" in str(exc.value)


@pytest.mark.asyncio
async def test_no_receipt_says_zero_requests_not_a_vague_sentence():
    ops, desktop = _run([None, None, None])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    message = str(exc.value)
    assert "0 次请求" in message
    assert "输入通道自检已通过" in message
    assert len(desktop.commands) == 3


@pytest.mark.asyncio
async def test_recovery_ladder_is_ctrl_space_then_refocus():
    """第 1 次失败切输入法；第 2 次失败重新聚焦控制台（Esc + Enter 清残留）。"""
    ops, desktop = _run([None, None, {"langs": "en-US"}])
    result = await ops.ensure_english_ime(desktop, TASK_ID)
    assert result["changed"] is False
    assert desktop.keys.count("Control+Space") == 1
    assert "Escape" in desktop.keys          # focus_console 清残留


@pytest.mark.asyncio
async def test_third_attempt_types_slower():
    """换一种输入节奏：第 3 次把敲键放慢。"""
    ops, desktop = _run([None, None, {"langs": "en-US"}])
    await ops.ensure_english_ime(desktop, TASK_ID)
    assert desktop.delays[0] == vps_ops.TYPING_DELAY
    assert desktop.delays[1] == vps_ops.TYPING_DELAY
    assert desktop.delays[2] == vps_ops.TYPING_DELAY_SLOW


@pytest.mark.asyncio
async def test_first_attempt_eaten_by_ime_then_second_works():
    ops, desktop = _run([None, {"langs": "en-US"}])
    result = await ops.ensure_english_ime(desktop, TASK_ID)
    assert result["changed"] is False
    assert desktop.keys.count("Control+Space") == 1
