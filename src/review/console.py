"""把 VPS 上的 PowerShell 控制台弄到「能敲命令」的状态。

为什么单独一个模块（2026-12-08 线上首次实跑踩出来的）：

worker 原来直接 ``type_command()`` 敲命令，**从不先打开/聚焦控制台**。
结果字符没有接收方，命令根本没进 PowerShell，后台的 canary 回执永远不来，
任务卡在 ``download_aab_on_vps`` 落 ``failed``。

``RemoteDesktop.ensure_console()`` 已经会按深蓝像素判断控制台在不在，
没开才点任务栏图标（控制台已开时点图标等于把它最小化），并点一下控制台正文拿焦点。
这里只补上「清掉上一轮留下的半行」——否则新命令会接在旧残句后面执行。
"""
from __future__ import annotations

import asyncio
import logging

log = logging.getLogger(__name__)

# 清残留：**先 Esc 再回车**。反过来（先回车）会把上一轮留下的半行**执行掉**，
# 那可能是条没敲完的下载命令。Esc 只清屏不执行，回车再拿个干净提示符。
_CLEAR_STEPS: tuple[tuple[str, float], ...] = (
    ("Escape", 0.6),
    ("Enter", 2.0),
)


class ConsoleError(Exception):
    """控制台没准备好。**消息里不许带分享链接、key、访问密码。**"""


async def focus_console(desktop, *, clear: bool = True) -> None:
    """保证控制台开着且有焦点；``clear=True`` 时再清掉残留输入。

    ``desktop`` 需要提供 ``ensure_console()``；返回的 state 里有 ``navy_ratio``。
    """
    try:
        state = await desktop.ensure_console()
    except Exception as exc:  # noqa: BLE001
        # 原样带出原因（它已经写清了「点了哪里、为什么判失败」），不要再套一层同义前缀——
        # 2026-12-09 线上就是这么变成「PowerShell 控制台没起来：PowerShell 控制台没起来」的。
        raise ConsoleError(str(exc)) from exc

    ratio = getattr(state, "navy_ratio", 0.0)
    log.info("review: 控制台已就绪（深蓝像素占比 %.4f）", ratio)

    if not clear:
        return
    for key, wait in _CLEAR_STEPS:
        await desktop.press(key)
        await asyncio.sleep(wait)
