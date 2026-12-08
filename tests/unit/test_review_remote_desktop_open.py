"""远程桌面 open()：两种面板形态 + 总超时 + 更明确的报错。

不碰真浏览器——用假页面/假上下文把 open() 走的分支都跑一遍。

2026-12-09 实测的两种形态：
- 库鸟云：密码 → 控制面板 → 点「进入远程」→ 新标签页里出现 canvas；
- 战斧云：密码 → 页面自己唤醒设备 → **同一个标签页**里出现 iframe，
  没有「进入远程」按钮也没有 canvas（老代码会直接报「控制面板上没有「进入远程」按钮」）。
"""
import asyncio

import pytest

import src.review.remote_desktop as rd
from src.review.remote_desktop import RemoteDesktop, RemoteDesktopError


class FakeLocator:
    def __init__(self, count=0, on_click=None):
        self._count = count
        self._on_click = on_click
        self.first = self
        self.clicks = 0
        self.filled: list[str] = []

    async def count(self):
        return self._count

    async def fill(self, value):
        self.filled.append(value)

    async def click(self):
        self.clicks += 1
        if self._on_click is not None:
            await self._on_click()

    async def wait_for(self, state=None, timeout=None):
        return None

    def filter(self, has_text=None):
        return self


class FakePage:
    """只实现 open() 用到的那点表面。wait_for_timeout 不真睡，靠计数推进状态。"""

    def __init__(self, *, password_inputs=1, confirm=1, enter=0, text="",
                 iframe_after=None, canvas_after=None, enter_after=None):
        self.password = FakeLocator(password_inputs)
        self.confirm = FakeLocator(confirm)
        self.enter = FakeLocator(enter)
        self.text = text
        self.waits = 0
        self._iframe_after = iframe_after
        self._canvas_after = canvas_after
        self._enter_after = enter_after
        self.goto_urls: list[str] = []
        self.popup_requested = False
        self.enter_clicks = 0

    def _enter_count(self):
        if self._enter_after is not None:
            return 1 if self.waits >= self._enter_after else 0
        return 1 if self.enter._count else 0

    async def goto(self, url, wait_until=None):
        self.goto_urls.append(url)

    async def wait_for_timeout(self, ms):
        self.waits += 1

    async def wait_for_load_state(self, state):
        return None

    def locator(self, selector):
        if selector == "input[type=password]":
            return self.password
        if selector == "canvas":
            return FakeLocator(1 if (self._canvas_after is not None
                                     and self.waits >= self._canvas_after) else 0)
        if selector == "iframe":
            return FakeLocator(1 if (self._iframe_after is not None
                                     and self.waits >= self._iframe_after) else 0)
        if selector == "button":
            return self.confirm
        raise AssertionError(f"未预期的选择器：{selector}")

    def get_by_role(self, role, name=None):
        if name == "进入远程":
            return FakeLocator(self._enter_count(), on_click=self._on_enter_click)
        return self.confirm

    async def _on_enter_click(self):
        self.enter_clicks += 1

    async def evaluate(self, expr):
        return self.text

    @property
    def frames(self):
        return [self]


class FakeContext:
    def __init__(self, popup_page=None):
        self._popup_page = popup_page
        self.expect_page_calls = 0

    def expect_page(self, timeout=None):
        self.expect_page_calls += 1
        context = self

        class _Info:
            @property
            def value(self):
                async def _get():
                    return context._popup_page
                return _get()

        class _Ctx:
            async def __aenter__(self):
                return _Info()

            async def __aexit__(self, *exc):
                return False

        return _Ctx()


def _desktop(page, context=None):
    desktop = RemoteDesktop("https://panel.invalid/share", "PW")
    desktop._page = page
    desktop._context = context or FakeContext()
    return desktop


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(rd, "WAKE_TIMEOUT_MS", 200)
    monkeypatch.setattr(rd, "_WAKE_POLL_MS", 1)
    monkeypatch.setattr(rd, "ENTER_TIMEOUT_MS", 20)
    monkeypatch.setattr(rd, "_ENTER_POLL_MS", 1)
    monkeypatch.setattr(rd, "_READY_ROUND_WAIT_MS", 1)
    monkeypatch.setattr(rd, "_READY_ROUNDS", 2)
    monkeypatch.setattr(rd, "_POPUP_TIMEOUT_MS", 100)


# ---------- 战斧云形态 ----------

@pytest.mark.asyncio
async def test_in_place_iframe_is_accepted_without_enter_button():
    page = FakePage(enter=0, iframe_after=2)
    context = FakeContext()
    desktop = _desktop(page, context)
    await desktop.open()
    assert context.expect_page_calls == 0     # 没有新标签页
    assert desktop.page is page               # 还是同一个标签页
    assert page.enter.clicks == 0             # 没点过「进入远程」
    assert page.password.filled == ["PW"]


@pytest.mark.asyncio
async def test_in_place_canvas_is_also_accepted():
    page = FakePage(enter=0, canvas_after=2)
    await _desktop(page).open()


@pytest.mark.asyncio
async def test_panel_error_text_fails_fast_with_hint():
    page = FakePage(enter=0, text="远程分享 密码错误，请重新输入")
    with pytest.raises(RemoteDesktopError) as exc:
        await _desktop(page).open()
    assert "密码错误" in str(exc.value)


@pytest.mark.asyncio
async def test_no_desktop_signal_gives_actionable_message():
    page = FakePage(enter=0, text="远程分享 确 定")
    with pytest.raises(RemoteDesktopError) as exc:
        await _desktop(page).open()
    message = str(exc.value)
    assert "进入远程" in message and "桌面" in message


# ---------- 库鸟云形态 ----------

@pytest.mark.asyncio
async def test_popup_path_still_used_when_enter_button_exists():
    popup = FakePage(enter=0, canvas_after=0)
    page = FakePage(enter=1)
    context = FakeContext(popup_page=popup)
    desktop = _desktop(page, context)
    await desktop.open()
    assert context.expect_page_calls == 1
    assert page.enter_clicks == 1
    assert desktop.page is popup            # 切到了新标签页


@pytest.mark.asyncio
async def test_late_enter_button_still_takes_the_popup_path():
    """库鸟云控制面板加载慢时，「进入远程」晚点出现也要走弹窗那条路。"""
    popup = FakePage(enter=0, canvas_after=0)
    page = FakePage(enter=0, enter_after=3)      # 提交密码后过几轮才出现
    context = FakeContext(popup_page=popup)
    desktop = _desktop(page, context)
    await desktop.open()
    assert context.expect_page_calls == 1
    assert page.enter_clicks == 1
    assert desktop.page is popup


# ---------- 报错与超时 ----------

@pytest.mark.asyncio
async def test_missing_password_box_says_link_or_panel():
    page = FakePage(password_inputs=0)
    with pytest.raises(RemoteDesktopError) as exc:
        await _desktop(page).open()
    assert "密码输入框" in str(exc.value)


@pytest.mark.asyncio
async def test_open_has_overall_timeout(monkeypatch):
    """卡住不能一直占着 worker 的串行锁：open() 必须有总超时。"""
    monkeypatch.setattr(rd, "OPEN_TIMEOUT_SECONDS", 0.05)

    async def _hang(self):
        await asyncio.sleep(5)

    monkeypatch.setattr(rd.RemoteDesktop, "_open", _hang)
    with pytest.raises(RemoteDesktopError) as exc:
        await _desktop(FakePage()).open()
    assert "超时" in str(exc.value)
