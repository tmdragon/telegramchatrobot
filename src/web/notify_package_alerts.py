"""通知接口「包名校验」的异常告警：发管理员群。

两种告警：
1. 包名不一致（mismatch）→ 通知被拦住，没发客户群、没改状态；
2. 项目表里没填包名（unverifiable）→ 没法校验，通知已照常发出去，提醒去补表。

复用 src/web/notify_alerts.py 的告警通道（管理群优先、回退管理员私聊、自带去重）。
单独成模块同样是因为 notify_alerts.py 贴着 200 行上限。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Optional

from src.bot.notify_package_templates import (
    render_package_mismatch_alert,
    render_package_unverifiable_alert,
)
from src.web.notify_alerts import send_alert

log = logging.getLogger(__name__)

ALERT_PREFIX_PACKAGE_MISMATCH = "alert:package-mismatch:"
ALERT_PREFIX_PACKAGE_UNVERIFIABLE = "alert:package-unverifiable:"


async def alert_package_mismatch(
    app, *, project, request_package_name: Optional[str], apk_url: str, now=None
) -> list[str]:
    """对方打的包名跟项目登记的不一致 → 告警管理员群。返回送达的 chat_id。"""
    now = now or datetime.now(timezone.utc)
    text = render_package_mismatch_alert(
        project_id=project.project_id,
        project_name=project.project_name,
        expected_package_name=project.package_name,
        request_package_name=request_package_name,
        apk_url=apk_url,
        now=now,
    )
    key = ALERT_PREFIX_PACKAGE_MISMATCH + "|".join(
        str(x or "")
        for x in (project.project_id, project.package_name, request_package_name)
    )
    return await send_alert(app, text, key=key)


async def alert_package_unverifiable(
    app, *, project, request_package_name: Optional[str], apk_url: str, now=None
) -> list[str]:
    """项目表里没填包名 → 没法校验，告警管理员群去补表。返回送达的 chat_id。"""
    now = now or datetime.now(timezone.utc)
    text = render_package_unverifiable_alert(
        project_id=project.project_id,
        project_name=project.project_name,
        request_package_name=request_package_name,
        apk_url=apk_url,
        now=now,
    )
    key = ALERT_PREFIX_PACKAGE_UNVERIFIABLE + "|".join(
        str(x or "") for x in (project.project_id, request_package_name)
    )
    return await send_alert(app, text, key=key)
