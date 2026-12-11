"""VpsOps 的输入法前置检查：没有中文就什么都不改；有就移除并复核；失败必须显式报错。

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
        self.keys: list[str] = []

    async def ensure_console(self):
        return SimpleNamespace(navy_ratio=0.2, rect=(0, 0, 1, 1), console_point=(1, 1))

    async def type_command(self, text, delay=120):
        self.commands.append(text)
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
    """超时调到 10ms；重试之间的 1.5 秒等待换成空操作。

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
    ops, desktop = _run([{"langs": "en-US"}])
    result = await ops.ensure_english_ime(desktop, TASK_ID)

    assert result == {"langs": "en-US", "before": "en-US", "changed": False}
    # 只敲了一条只读命令；没有移除命令，也没有 Ctrl+Space。
    assert len(desktop.commands) == 1
    assert "Set-WinUserLanguageList" not in desktop.commands[0]
    assert "Control+Space" not in desktop.keys


@pytest.mark.asyncio
async def test_chinese_ime_is_removed_and_rechecked():
    ops, desktop = _run([
        {"langs": "zh-CN,en-US"},
        {"langs": "en-US", "removed": "1"},
    ])
    result = await ops.ensure_english_ime(desktop, TASK_ID)

    assert result["changed"] is True
    assert result["before"] == "zh-CN,en-US"
    assert result["langs"] == "en-US"
    assert len(desktop.commands) == 2
    assert "Set-WinUserLanguageList" not in desktop.commands[0]
    assert "Set-WinUserLanguageList -LanguageList en-US -Force" in desktop.commands[1]
    assert "/api/review/vps-ime-check/" in desktop.commands[0]
    assert "/api/review/vps-ime-remove/" in desktop.commands[1]


@pytest.mark.asyncio
async def test_removal_that_leaves_chinese_behind_fails_loudly():
    ops, desktop = _run([
        {"langs": "zh-CN,en-US"},
        {"langs": "zh-CN,en-US"},
    ])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    assert "仍有中文" in str(exc.value)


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
async def test_no_receipt_at_all_is_reported_and_never_silently_passes():
    ops, desktop = _run([None, None, None])
    with pytest.raises(VpsError) as exc:
        await ops.ensure_english_ime(desktop, TASK_ID)
    message = str(exc.value)
    assert "一次都没收到" in message
    assert len(desktop.commands) == 3          # 三次都试过
    assert desktop.keys.count("Control+Space") == 2


@pytest.mark.asyncio
async def test_first_attempt_eaten_by_ime_then_second_works():
    """前置步骤自己敲的命令也可能被中文输入法吃掉：收不到回执就按一次 Ctrl+Space 再试。"""
    ops, desktop = _run([None, {"langs": "en-US"}])
    result = await ops.ensure_english_ime(desktop, TASK_ID)
    assert result["changed"] is False
    assert desktop.keys.count("Control+Space") == 1
