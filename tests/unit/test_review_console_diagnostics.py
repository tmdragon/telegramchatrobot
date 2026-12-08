"""控制台起不来时的报错与日志：要说清「点了哪里、为什么判失败」。

2026-12-09 线上实测（战斧云 VPS-005）：`ensure_console()` 两次点击后仍报
「PowerShell 控制台没起来」，还被 console.py 套了一层同义前缀变成
「PowerShell 控制台没起来：PowerShell 控制台没起来」——看不出点了哪儿。
"""
import pytest

from src.review.console import ConsoleError, focus_console
from src.review.remote_desktop import (
    CONSOLE_NAVY_RATIO,
    PS_ICON_REL,
    DesktopState,
    RemoteDesktop,
    RemoteDesktopError,
)

RECT = (0, 4, 1597, 1021)


class _Mouse:
    def __init__(self):
        self.clicks: list[tuple[int, int]] = []

    async def click(self, x, y):
        self.clicks.append((int(x), int(y)))


class _Page:
    def __init__(self):
        self.mouse = _Mouse()
        self.waits = 0

    async def wait_for_timeout(self, ms):
        self.waits += 1


class _NeverOpen(RemoteDesktop):
    """控制台永远不开：每次截图都返回没有深蓝像素的状态。"""

    def __init__(self):
        super().__init__("https://panel.invalid/share", "PW")
        self._page = _Page()

    async def state(self) -> DesktopState:
        return DesktopState(RECT, 0.0024, None)


class _AlreadyOpen(RemoteDesktop):
    def __init__(self):
        super().__init__("https://panel.invalid/share", "PW")
        self._page = _Page()

    async def state(self) -> DesktopState:
        return DesktopState(RECT, 0.14, (500, 500))


@pytest.mark.asyncio
async def test_failure_message_names_the_click_point_and_the_threshold():
    desktop = _NeverOpen()
    with pytest.raises(RemoteDesktopError) as exc:
        await desktop.ensure_console()
    message = str(exc.value)
    expected_x = int(RECT[0] + (RECT[2] - RECT[0]) * PS_ICON_REL[0])
    expected_y = int(RECT[1] + (RECT[3] - RECT[1]) * PS_ICON_REL[1])
    assert f"{expected_x},{expected_y}" in message       # 点了哪儿
    assert "0.0024" in message                            # 看到的深蓝占比
    assert str(CONSOLE_NAVY_RATIO) in message             # 判定阈值
    assert "任务栏" in message and "PowerShell" in message
    assert len(desktop.page.mouse.clicks) == 2            # 确实点了两次


@pytest.mark.asyncio
async def test_console_module_does_not_duplicate_the_message():
    """console.py 不要再套一层同义前缀（原来会变成同一句话出现两遍）。"""
    desktop = _NeverOpen()
    with pytest.raises(ConsoleError) as exc:
        await focus_console(desktop)
    message = str(exc.value)
    assert message.count("PowerShell 控制台没起来") == 0
    assert message == message.strip()
    assert "任务栏" in message


@pytest.mark.asyncio
async def test_already_open_console_is_left_alone():
    """控制台已经开着时不能去点任务栏图标（那会把它最小化）。"""
    desktop = _AlreadyOpen()
    state = await desktop.ensure_console()
    assert state.navy_ratio == 0.14
    assert desktop.page.mouse.clicks == [(500, 500)]      # 只点了控制台正文拿焦点
