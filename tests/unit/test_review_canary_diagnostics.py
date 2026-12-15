"""canary 自检的诊断：把「服务端没收到」「收到但被拒」「收到过但没等到」分开报。

2026-12-08 线上两条任务只留下一句「canary 回执一直没到」，nginx 里零请求，
事后没法区分是命令没敲进控制台、curl 没发出去，还是令牌对不上——这里锁住新的行为。
"""
import asyncio

import pytest

import src.review.vps_ops as vps_ops
from src.review.vps_ops import VpsError, VpsOps
from src.review.vps_report import KIND_CANARY, ReportRegistry

TASK_ID = "task-1"
SECRET = "s" * 32


class FakeDesktop:
    def __init__(self):
        self.commands: list[str] = []
        self.keys: list[str] = []

    async def ensure_console(self):
        return type("S", (), {"navy_ratio": 0.2, "rect": (0, 0, 1, 1),
                              "console_point": (1, 1)})()

    async def type_command(self, text, delay=120):
        self.commands.append(text)

    async def press(self, key):
        self.keys.append(key)


@pytest.fixture(autouse=True)
def fast(monkeypatch):
    monkeypatch.setattr(vps_ops, "CANARY_TIMEOUT", 0.01)


def _ops(registry):
    return VpsOps(registry=registry, secret=SECRET, callback_base="https://gplove.me")


@pytest.mark.asyncio
async def test_no_request_at_all_says_command_never_reached_vps():
    registry = ReportRegistry()
    desktop = FakeDesktop()
    with pytest.raises(VpsError) as exc:
        await _ops(registry).ensure_clean_input(desktop, TASK_ID)
    message = str(exc.value)
    assert "0 次请求" in message
    assert "canary 命令没敲进控制台" in message
    assert "curl" in message
    assert len(desktop.commands) == 3          # 三次都试过


@pytest.mark.asyncio
async def test_rejected_requests_are_reported_as_rejected():
    registry = ReportRegistry()
    desktop = FakeDesktop()

    async def _reject():
        registry.note_arrival(TASK_ID, KIND_CANARY, accepted=False)

    # 每次敲完回车，服务端都收到但被拒（令牌对不上）。
    original_press = desktop.press
    executed = 0

    async def press(key):
        nonlocal executed
        await original_press(key)
        # 恢复动作里的 focus_console 自己也会按 Esc + Enter 清残留；那次回车没有执行任何
        # 命令，不该算一次到达（2026-12-14 起 canary 第二次失败后会重新聚焦控制台）。
        if key == "Enter" and len(desktop.commands) > executed:
            executed += 1
            await _reject()

    desktop.press = press
    with pytest.raises(VpsError) as exc:
        await _ops(registry).ensure_clean_input(desktop, TASK_ID)
    message = str(exc.value)
    assert "全部被拒" in message
    assert "3 次" in message


@pytest.mark.asyncio
async def test_accepted_but_never_delivered_is_the_third_case():
    registry = ReportRegistry()
    desktop = FakeDesktop()

    async def press(key):
        if key == "Enter":
            registry.note_arrival(TASK_ID, KIND_CANARY, accepted=True)

    desktop.press = press
    with pytest.raises(VpsError) as exc:
        await _ops(registry).ensure_clean_input(desktop, TASK_ID)
    assert "收到过" in str(exc.value)


@pytest.mark.asyncio
async def test_arrival_counters_are_reset_between_rounds():
    registry = ReportRegistry()
    registry.note_arrival(TASK_ID, KIND_CANARY, accepted=False)
    assert registry.arrivals(TASK_ID, KIND_CANARY)["total"] == 1
    registry.reset_arrivals(TASK_ID, KIND_CANARY)
    assert registry.arrivals(TASK_ID, KIND_CANARY) == {"total": 0, "accepted": 0, "rejected": 0}


@pytest.mark.asyncio
async def test_success_path_still_passes_and_counts_reset():
    registry = ReportRegistry()
    desktop = FakeDesktop()

    async def press(key):
        if key == "Enter":
            registry.note_arrival(TASK_ID, KIND_CANARY, accepted=True)
            registry.deliver(TASK_ID, KIND_CANARY, {"ok": True})

    desktop.press = press
    await _ops(registry).ensure_clean_input(desktop, TASK_ID)
    assert len(desktop.commands) == 1


def test_arrival_tracking_is_bounded():
    registry = ReportRegistry()
    for i in range(400):
        registry.note_arrival(f"task-{i}", KIND_CANARY, accepted=False)
    assert len(registry._arrivals) <= 256


def test_reset_clears_arrivals():
    registry = ReportRegistry()
    registry.note_arrival(TASK_ID, KIND_CANARY, accepted=True)
    registry.reset()
    assert registry.arrivals(TASK_ID, KIND_CANARY)["total"] == 0
