"""通知接口发完客户群之后，把项目状态写成「对方验收中」。

从 notify_service.py 拆出来（那边已经贴着 200 行上限）：状态写回是附加动作，
成功与否都不影响通知本身，失败只记日志 + 告警管理员群。
"""
from __future__ import annotations

import logging

from src.web.notify_alerts import alert_status_write_failed
from src.web.status_writer import STATUS_CLIENT_REVIEW, set_project_status

log = logging.getLogger(__name__)


async def mark_client_review(app, project_id: str) -> bool:
    """把状态写成「对方验收中」。返回是否真的改了（失败/已是对的状态都返回 False）。"""
    try:
        result = await set_project_status(
            app, project_id, value=STATUS_CLIENT_REVIEW, actor="notify-api"
        )
    except Exception:  # noqa: BLE001 —— set_project_status 本身不抛，这里只是兜底
        log.exception("status write crashed for notify (project=%s)", project_id)
        return False
    if result.ok:
        return result.written
    log.warning(
        "notify: 状态写回失败 project=%s target=%s error=%s",
        project_id, STATUS_CLIENT_REVIEW, result.error,
    )
    try:
        await alert_status_write_failed(
            app,
            project_id=project_id,
            target_status=STATUS_CLIENT_REVIEW,
            error=result.error or "unknown error",
            actor="notify-api",
        )
    except Exception:  # noqa: BLE001 —— 告警失败也不能让通知接口报错
        log.exception("notify: 状态写回告警失败 project=%s", project_id)
    return False
