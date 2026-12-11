"""Playwright 驱动网页远程桌面（库鸟云 / 战斧云两种面板形态）。

实测（2026-12-08 Windows headless、2026-12-09 Ubuntu headless）得到的配方与坑，
**每一条都是踩出来的**：

- 两种面板形态（2026-12-09 实测）：
  - **库鸟云**（home.kuniaovps.com）：输完访问密码落到**控制面板页**，点「进入远程」会
    **新开第二个标签页**，画布在那儿；守在控制面板页等画布会 60 秒超时。
  - **战斧云**（mmsv5.zhanfubrowser.com）：输完密码点「确 定」后页面**自己唤醒设备**
    （文案「正在启动设备…20s左右完成唤醒」），随后**同一个标签页**变成
    ``iframe#sessionIframe``，桌面在 iframe 里——**没有「进入远程」按钮、也没有 canvas**。
    早期版本只认库鸟云那套，会直接报「控制面板上没有「进入远程」按钮」。
- 画布是 **2D 上下文**（不是 WebGL），headless 直接跑，不需要 Xvfb / GPU 参数。
- 桌面可能被黑边缩放进画布，**坐标必须每次从截图重新量**，不能写死。
- PowerShell 控制台是深蓝底（``#012456``）：按像素判断它在不在。
  **已经开着且是活动窗口时，点它的任务栏图标 = 最小化**，所以要先判断再决定动不动它。
  打开控制台用**键盘**（``Control+Escape`` → 输入 ``powershell`` → 回车）：
  网页远程桌面**不转发 Win 键**（``Meta+R`` / ``Meta+X`` 实测无反应），任务栏图标位置又因机器而异
  （战斧云 VPS-005 上点到了搜索框）。点任务栏图标只作为兜底。
- VPS 上的微软拼音会吃掉带 Shift 的字符之后的字母，回车也会被输入法组合吞掉；
  ``Ctrl+Space`` 能关掉它，但它是**双向开关**，所以由调用方用 canary 判断要不要按。
- 网页客户端**不桥接浏览器剪贴板**，命令只能靠键盘敲（实测两次 Ctrl+V 都贴不进去）。

本模块只负责「把屏幕操作做对」，不负责判断命令是否成功——那由回传接口负责。
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

VIEWPORT = {"width": 1600, "height": 1024}

# 任务栏 PowerShell 图标在「桌面矩形」里的相对位置（满屏 1600x1024 上量到 124,1003）。
PS_ICON_REL = (0.0775, 0.9795)

# 深蓝像素占比低于这个值就认为控制台没开。
# 实测：控制台开着约 0.14–0.76，最小化时 0.00；0.05 能把两者分开。
#
# 2026-12-08 在 Ubuntu 服务器上重新量过：关着 0.0001，开着只有 **0.0511**——
# 阈值 0.05 只剩 2% 余量，稍微掉一点就会「开着」被判成「没开」，
# 于是点任务栏图标把已经开着的控制台**最小化**（实测坑 4），最后直接报
# 「控制台没起来」。所以阈值降到 0.02：关着（0.0001）仍远低于它，
# 开着（0.0511）则有 2.5 倍余量，Windows 上实测的 0.14–0.76 也不受影响。
CONSOLE_NAVY_RATIO = 0.02

_POPUP_TIMEOUT_MS = 30000
_CANVAS_TIMEOUT_MS = 60000
_READY_ROUNDS = 12
_READY_ROUND_WAIT_MS = 5000

# 整个 open() 的总超时：卡住会占住 worker 的串行锁，必须有上限。
OPEN_TIMEOUT_SECONDS = 180.0
# 提交密码后给「进入远程」按钮一点出现时间（库鸟云要先落到控制面板页）。
ENTER_TIMEOUT_MS = 8000
_ENTER_POLL_MS = 500
# 战斧云：提交密码后页面自己唤醒设备（页面文案写「20s左右完成唤醒」），这段时间里
# 既没有「进入远程」按钮也没有桌面，得一直等。
WAKE_TIMEOUT_MS = 90000
_WAKE_POLL_MS = 2000
_WAKE_KEYWORDS = ("正在启动设备", "唤醒中", "正在连接")
# 面板明确说「不行」的字样：看到就立刻报错，别再白等。
_ERROR_KEYWORDS = ("密码错误", "密码不正确", "链接已失效", "链接失效", "已过期", "无权访问")


class RemoteDesktopError(Exception):
    """远程桌面这一侧出了状况。**消息里不许带分享链接、key、访问密码。**"""


@dataclass(frozen=True)
class DesktopState:
    """一次截图的分析结果。"""

    rect: tuple[int, int, int, int]  # 桌面在画布里的矩形 (x0, y0, x1, y1)
    navy_ratio: float
    console_point: tuple[int, int] | None  # 控制台正文里一个可点的点


def _is_navy(px: tuple[int, int, int]) -> bool:
    r, g, b = px
    return r < 90 and g < 90 and 40 < b < 160 and b > r + 25


def _console_ready(state: "DesktopState") -> bool:
    """控制台是否已经开着（深蓝像素够多，且能拿到正文里一个可点的点）。"""
    return state.navy_ratio >= CONSOLE_NAVY_RATIO and state.console_point is not None


def analyse(png_bytes: bytes) -> DesktopState:
    """从截图里量出桌面矩形、控制台深蓝占比、以及控制台正文里一个可点的点。"""
    from PIL import Image  # 延迟导入：没装 Pillow 时只有真正跑自动化才会报错

    image = Image.open(io.BytesIO(png_bytes)).convert("RGB")
    width, height = image.size

    minx, miny, maxx, maxy = width, height, -1, -1
    for y in range(0, height, 4):
        for x in range(0, width, 4):
            r, g, b = image.getpixel((x, y))
            if max(r, g, b) > 30:
                minx, miny = min(minx, x), min(miny, y)
                maxx, maxy = max(maxx, x), max(maxy, y)
    rect = (minx, miny, maxx + 1, maxy + 1) if maxx >= 0 else (0, 0, width, height)

    hits: list[tuple[int, int]] = []
    total = 0
    for y in range(rect[1], rect[3], 8):
        for x in range(rect[0], rect[2], 8):
            total += 1
            if _is_navy(image.getpixel((x, y))):
                hits.append((x, y))
    if not hits:
        return DesktopState(rect, 0.0, None)
    hits.sort()
    return DesktopState(rect, len(hits) / max(total, 1), hits[len(hits) // 2])


class RemoteDesktop:
    """一次远程桌面会话。用 ``async with`` 打开，退出时关掉浏览器。"""

    def __init__(self, share_url: str, password: str, *, headless: bool = True) -> None:
        self._share_url = share_url
        self._password = password
        self._headless = headless
        self._pw = None
        self._browser = None
        self._context = None
        self._page = None

    async def __aenter__(self) -> "RemoteDesktop":
        from playwright.async_api import async_playwright

        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(
            headless=self._headless,
            args=["--window-size=1600,1024", "--disable-gpu-sandbox"],
        )
        self._context = await self._browser.new_context(viewport=VIEWPORT)
        self._page = await self._context.new_page()
        return self

    async def __aexit__(self, *exc_info) -> None:
        # 关不掉不该盖掉真正的错误，所以各自吞掉异常。
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:  # noqa: BLE001
                pass
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
        self._page = self._context = self._browser = self._pw = None

    @property
    def page(self):
        if self._page is None:
            raise RemoteDesktopError("远程桌面会话还没打开")
        return self._page

    # ---------- 打开远程桌面 ----------

    async def open(self) -> None:
        """分享页 → 填访问密码 → 进桌面。

        两种面板形态都支持（2026-12-09 实测）：

        - **库鸟云**：密码 → 控制面板 → 点「进入远程」→ **新标签页**里出现 canvas；
        - **战斧云**：密码 → 页面自己唤醒设备（约 20s）→ **同一个标签页**里出现
          ``iframe#sessionIframe``，桌面在 iframe 里，没有「进入远程」按钮也没有 canvas。

        整个过程有总超时（:data:`OPEN_TIMEOUT_SECONDS`），卡住不会一直占着 worker 的串行锁。
        """
        try:
            await asyncio.wait_for(self._open(), timeout=OPEN_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            raise RemoteDesktopError(
                f"打开远程桌面超时（{int(OPEN_TIMEOUT_SECONDS)} 秒内没进到桌面）"
            ) from None

    async def _open(self) -> None:
        page = self.page
        await page.goto(self._share_url, wait_until="domcontentloaded")
        await page.wait_for_timeout(3000)

        password_box = page.locator("input[type=password]")
        if await password_box.count() == 0:
            raise RemoteDesktopError("分享页上没有密码输入框（链接可能已失效，或面板改版了）")
        await password_box.first.fill(self._password)
        await page.wait_for_timeout(500)

        confirm = page.get_by_role("button", name="确 认")
        if await confirm.count() == 0:
            confirm = page.locator("button").filter(has_text="确")
        if await confirm.count() == 0:
            raise RemoteDesktopError("分享页上没有确认按钮（面板改版了？）")
        await confirm.first.click()

        enter = await self._wait_enter_button()
        if enter is not None:
            await self._open_via_popup(enter)
        else:
            await self._open_in_place()
        await self._wait_ready()

    async def _wait_enter_button(self):
        """等「进入远程」出现（库鸟云要先落到控制面板页）；一直不出现就返回 None。"""
        deadline = time.monotonic() + ENTER_TIMEOUT_MS / 1000
        while time.monotonic() < deadline:
            enter = self.page.get_by_role("button", name="进入远程")
            if await enter.count() > 0:
                return enter
            await self.page.wait_for_timeout(_ENTER_POLL_MS)
        return None

    async def _open_via_popup(self, enter) -> None:
        """库鸟云：点「进入远程」→ 新标签页 → 等 canvas。"""
        try:
            async with self._context.expect_page(timeout=_POPUP_TIMEOUT_MS) as popup_info:
                await enter.first.click()
            remote = await popup_info.value
            await remote.wait_for_load_state("domcontentloaded")
        except Exception as exc:  # noqa: BLE001
            # 不退回控制面板页：画布不在那儿，退回去只会白等 60 秒。
            raise RemoteDesktopError("没等到远程桌面标签页") from exc
        self._page = remote
        await remote.wait_for_timeout(4000)

        canvas = remote.locator("canvas")
        try:
            await canvas.first.wait_for(state="visible", timeout=_CANVAS_TIMEOUT_MS)
        except Exception as exc:  # noqa: BLE001
            raise RemoteDesktopError("远程桌面画布没出现") from exc

    async def _open_in_place(self) -> None:
        """战斧云：没有「进入远程」按钮，页面自己唤醒设备，桌面出现在同一个标签页里。

        等待期间如果「进入远程」按钮冒出来了（面板加载慢的库鸟云），照样走弹窗那条路。
        """
        page = self.page
        deadline = time.monotonic() + WAKE_TIMEOUT_MS / 1000
        while time.monotonic() < deadline:
            if await page.locator("canvas").count() > 0:
                return
            if await page.locator("iframe").count() > 0:
                return
            enter = page.get_by_role("button", name="进入远程")
            if await enter.count() > 0:
                await self._open_via_popup(enter)
                return
            text = await self._page_text()
            hit = next((word for word in _ERROR_KEYWORDS if word in text), None)
            if hit is not None:
                raise RemoteDesktopError(f"面板拒绝了这次访问（页面提示「{hit}」）：链接失效或密码不对")
            await page.wait_for_timeout(_WAKE_POLL_MS)
        raise RemoteDesktopError(
            "提交密码后没等到远程桌面：页面上既没有「进入远程」按钮，也没出现桌面画面"
        )

    async def _page_text(self) -> str:
        """页面 + 所有 iframe 的可见文本（唤醒提示可能出现在 iframe 里）。"""
        parts: list[str] = []
        for frame in self.page.frames:
            try:
                parts.append(await frame.evaluate(
                    "() => document.body ? document.body.innerText : ''"))
            except Exception:  # noqa: BLE001 —— 帧拆了/还没加载完，跳过
                continue
        return " ".join(parts)

    async def _wait_ready(self) -> None:
        """等唤醒/连接提示消失（最多 :data:`_READY_ROUNDS` 轮）。"""
        for _ in range(_READY_ROUNDS):
            await self.page.wait_for_timeout(_READY_ROUND_WAIT_MS)
            text = await self._page_text()
            if not any(word in text for word in _WAKE_KEYWORDS):
                return

    # ---------- 控制台 ----------

    async def state(self) -> DesktopState:
        return analyse(await self.screenshot())

    async def _click_rel(self, rect: tuple[int, int, int, int], rel: tuple[float, float]) -> None:
        x = rect[0] + (rect[2] - rect[0]) * rel[0]
        y = rect[1] + (rect[3] - rect[1]) * rel[1]
        await self.page.mouse.click(int(x), int(y))

    async def ensure_console(self) -> DesktopState:
        """保证 PowerShell 控制台可见并拿到焦点。

        打开方式（2026-12-09 在战斧云 VPS-005 上受控实测）：

        1. **主路径：键盘** —— ``Control+Escape`` 打开开始菜单 → 输入 ``powershell`` →
           等搜索结果出来 → 回车（一次没开就再回一次）。
           网页远程桌面**不转发 Win 键**（``Meta+R`` / ``Meta+X`` 实测屏幕毫无变化），
           所以不用 Win 组合键；``Control+Escape`` 是实测可用的。
        2. **兜底：点任务栏图标**（旧路径）。坐标是按库鸟云桌面量的，
           战斧云上会点到搜索框——只在键盘路径失败后才用。

        控制台已经开着时**什么都不按**：点任务栏图标会把它最小化。
        """
        state = await self.state()
        if _console_ready(state):
            return await self._focus_console(state)

        log.info("review: 控制台没开（深蓝占比 %.4f），先用键盘打开", state.navy_ratio)
        state = await self._open_console_by_keyboard()
        if state is None:
            log.info("review: 键盘没打开控制台，改点任务栏 %s", self._taskbar_point(
                (await self.state()).rect))
            state = await self._open_console_by_taskbar()
        if state is None:
            seen = await self.state()
            raise RemoteDesktopError(
                "没能打开 PowerShell 控制台：按了 Control+Escape → 输入 powershell → 回车（两轮），"
                f"又点了任务栏（{self._taskbar_point(seen.rect)}）两次，"
                f"深蓝像素占比仍只有 {seen.navy_ratio:.4f}（判定阈值 {CONSOLE_NAVY_RATIO}）。"
                "这台机器可能没装 PowerShell、开始菜单搜索被禁用，或桌面还没就绪"
            )
        return await self._focus_console(state)

    async def _focus_console(self, state: DesktopState) -> DesktopState:
        """点一下控制台正文拿焦点（不是点图标）。"""
        await self.page.mouse.click(*state.console_point)
        await self.page.wait_for_timeout(1500)
        return state

    async def _open_console_by_keyboard(self) -> DesktopState | None:
        """Control+Escape → powershell → 回车。返回打开后的状态；打不开返回 None。"""
        for _ in range(2):                       # 整轮重试一次
            await self.press("Control+Escape")
            await self.page.wait_for_timeout(1500)
            await self.type_command("powershell", delay=120)
            await self.page.wait_for_timeout(3000)   # 等搜索结果出来再回车
            for _ in range(2):                    # 回车一次没开就再回一次
                await self.press("Enter")
                await self.page.wait_for_timeout(5000)
                state = await self.state()
                if _console_ready(state):
                    return state
            await self.press("Escape")            # 关掉开始菜单再试下一轮
            await self.page.wait_for_timeout(2000)
        return None

    async def _open_console_by_taskbar(self) -> DesktopState | None:
        """兜底：点任务栏图标（旧路径，坐标按库鸟云桌面量的）。"""
        state = await self.state()
        for _ in range(2):
            await self._click_rel(state.rect, PS_ICON_REL)
            await self.page.wait_for_timeout(6000)
            state = await self.state()
            if _console_ready(state):
                return state
        return None

    def _taskbar_point(self, rect: tuple[int, int, int, int]) -> str:
        """这次实际会点到的屏幕坐标（只用于日志与报错）。"""
        x = rect[0] + (rect[2] - rect[0]) * PS_ICON_REL[0]
        y = rect[1] + (rect[3] - rect[1]) * PS_ICON_REL[1]
        return f"{int(x)},{int(y)}"

    # ---------- 输入 ----------

    async def type_command(self, text: str, *, delay: int = 120) -> None:
        """逐字符敲命令。延时是必须的：太快会丢字。

        2026-12-11 起改走 :func:`src.review.typing.type_text`：网页远程桌面不转发
        ``keyboard.type()`` 的 Shift 修饰，大写和 ``:`` ``?`` ``|`` ``$`` 等符号会被敲成
        没加 Shift 的样子（实测与原因见该模块 docstring）。
        """
        from src.review.typing import type_text

        await type_text(self.page, text, gap=delay / 1000)
        await self.page.wait_for_timeout(1200)

    async def press(self, key: str) -> None:
        await self.page.keyboard.press(key)

    async def screenshot(self) -> bytes:
        return await self.page.screenshot()
