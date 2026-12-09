"""控制台打开方式：键盘优先（Control+Escape → powershell → 回车），任务栏点击只作兜底。

2026-12-09 在战斧云 VPS-005 上受控实测（用户授权）：
- `Meta+R` / `Meta+X`：网页远程桌面**不转发 Win 键**，屏幕毫无变化；
- `Control+Escape` → 输入 `powershell` → 回车（一次没开再回一次）：控制台打开，
  随后敲 `echo ok` 屏幕出现 `ok`，证明键盘输入进到了 iframe 里的桌面；
- 任务栏点击（旧路径）在战斧云上点到了搜索框，所以只能当兜底。
"""
import pytest

from src.review.console import ConsoleError, focus_console
from src.review.remote_desktop import (
    CONSOLE_NAVY_RATIO,
    DesktopState,
    RemoteDesktop,
    RemoteDesktopError,
)

RECT = (0, 4, 1597, 1021)
CLOSED = DesktopState(RECT, 0.0024, None)
OPEN = DesktopState(RECT, 0.3571, (504, 756))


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


class _FakeDesktop(RemoteDesktop):
    """按键/输入都记下来；`opens_after_enters` 控制第几次回车后控制台出现。"""

    def __init__(self, *, already_open=False, opens_after_enters=None, taskbar_opens=False):
        super().__init__("https://panel.invalid/share", "PW")
        self._page = _Page()
        self.keys: list[str] = []
        self.typed: list[str] = []
        self.enters = 0
        self._already_open = already_open
        self._opens_after_enters = opens_after_enters
        self._taskbar_opens = taskbar_opens

    async def state(self) -> DesktopState:
        if self._already_open:
            return OPEN
        if self._opens_after_enters is not None and self.enters >= self._opens_after_enters:
            return OPEN
        if self._taskbar_opens and self._page.mouse.clicks:
            return OPEN
        return CLOSED

    async def press(self, key):
        self.keys.append(key)
        if key == "Enter":
            self.enters += 1

    async def type_command(self, text, *, delay=120):
        self.typed.append(text)


# ---------- 已开着：什么都不按 ----------

@pytest.mark.asyncio
async def test_already_open_console_is_left_alone():
    desktop = _FakeDesktop(already_open=True)
    state = await desktop.ensure_console()
    assert state.navy_ratio == 0.3571
    assert desktop.keys == [] and desktop.typed == []
    assert desktop.page.mouse.clicks == [(504, 756)]     # 只点正文拿焦点


# ---------- 键盘主路径 ----------

@pytest.mark.asyncio
async def test_keyboard_opens_the_console_and_taskbar_is_not_clicked():
    desktop = _FakeDesktop(opens_after_enters=1)
    state = await desktop.ensure_console()
    assert state.console_point == (504, 756)
    assert "Control+Escape" in desktop.keys
    assert desktop.typed == ["powershell"]
    assert desktop.enters >= 1
    # 键盘就打开了：不能去点任务栏（那是不稳的旧路径）
    assert desktop.page.mouse.clicks == [(504, 756)]


@pytest.mark.asyncio
async def test_second_enter_is_tried_when_the_first_does_not_open_it():
    desktop = _FakeDesktop(opens_after_enters=2)
    await desktop.ensure_console()
    assert desktop.enters >= 2
    assert "Control+Escape" in desktop.keys


@pytest.mark.asyncio
async def test_whole_keyboard_round_is_retried_before_falling_back():
    desktop = _FakeDesktop(opens_after_enters=99)   # 键盘怎么都打不开
    with pytest.raises(RemoteDesktopError):
        await desktop.ensure_console()
    assert desktop.keys.count("Control+Escape") == 2   # 整轮重试一次
    assert desktop.page.mouse.clicks                  # 之后才点任务栏兜底


# ---------- 兜底与报错 ----------

@pytest.mark.asyncio
async def test_taskbar_click_is_only_a_fallback_and_can_still_work():
    desktop = _FakeDesktop(taskbar_opens=True)
    state = await desktop.ensure_console()
    assert state.console_point == (504, 756)
    assert "Control+Escape" in desktop.keys            # 先试了键盘
    assert desktop.page.mouse.clicks[0] != (504, 756)   # 第一次点的是任务栏


@pytest.mark.asyncio
async def test_failure_message_names_the_keys_and_what_was_seen():
    desktop = _FakeDesktop()
    with pytest.raises(RemoteDesktopError) as exc:
        await desktop.ensure_console()
    message = str(exc.value)
    assert "Control+Escape" in message and "powershell" in message
    assert "0.0024" in message and str(CONSOLE_NAVY_RATIO) in message
    assert "任务栏" in message


@pytest.mark.asyncio
async def test_console_module_does_not_duplicate_the_message():
    """console.py 不要再套一层同义前缀（原来会变成同一句话出现两遍）。"""
    desktop = _FakeDesktop()
    with pytest.raises(ConsoleError) as exc:
        await focus_console(desktop)
    assert "Control+Escape" in str(exc.value)
    assert str(exc.value) == str(exc.value).strip()
