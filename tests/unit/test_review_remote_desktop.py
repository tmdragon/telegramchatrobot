"""远程桌面像素分析的单测：控制台开/关的判定。

不碰真浏览器——只喂合成截图。
"""
import io

import pytest

from PIL import Image

from src.review.remote_desktop import CONSOLE_NAVY_RATIO, analyse

# 深蓝底：#012456（实测 PowerShell 控制台的底色）。
NAVY = (1, 36, 86)
# 桌面底色：浅灰白（实测远程桌面上的 Chrome 窗口）。
LIGHT = (222, 231, 239)


def _png(pixels: dict[tuple[int, int], tuple[int, int, int]], size=(1600, 1024)) -> bytes:
    img = Image.new("RGB", size, LIGHT)
    for (x, y), colour in pixels.items():
        img.putpixel((x, y), colour)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _navy_block(origin=(0, 0), width=1600, height=1024, colour=NAVY) -> dict:
    x0, y0 = origin
    return {(x, y): colour for x in range(x0, x0 + width) for y in range(y0, y0 + height)}


def test_console_open_is_detected():
    """整屏深蓝 = 控制台开着，占比远高于阈值。"""
    state = analyse(_png(_navy_block()))
    assert state.navy_ratio > CONSOLE_NAVY_RATIO
    assert state.console_point is not None


def test_console_closed_is_detected():
    """没有深蓝像素 = 控制台没开。"""
    state = analyse(_png({}))
    assert state.navy_ratio < CONSOLE_NAVY_RATIO
    assert state.console_point is None


def test_threshold_separates_ubuntu_measured_values():
    """Ubuntu 服务器实测：开着 0.0511、关着 0.0001。

    阈值必须把两者分开，而且开着那一侧要留出余量——
    只剩 2% 余量时，稍微掉一点就会把开着的控制台判成没开，
    于是点任务栏图标把它最小化（实测坑 4），最后直接报「控制台没起来」。
    """
    closed = 0.0001
    opened = 0.0511
    assert closed < CONSOLE_NAVY_RATIO < opened
    # 开着那一侧至少留 2 倍余量。
    assert opened / CONSOLE_NAVY_RATIO >= 2.0


def test_threshold_still_below_windows_measured_values():
    """Windows 实测：开着 0.14–0.76、最小化 0.00；阈值不能高过 0.14。"""
    assert CONSOLE_NAVY_RATIO < 0.14


def test_threshold_not_so_low_as_to_false_positive():
    """阈值也不能低到把「没开」当成「开着」。"""
    assert CONSOLE_NAVY_RATIO > 0.001
