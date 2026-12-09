"""通知接口的「APK 包名一致性校验」。

需求（2026-12-08）：对方通过 ``POST /api/v1/notify/project`` 告知我们 APK 已经打出来时，
要校验对方打出来的包的包名是否与项目保持一致。

两个包名各自的来源：

- **应有包名** = 后台项目表（Google Sheets）里的「包名」列，即 ``project.package_name``。
  这是唯一权威值；消息里发给客户群的包名也一直是它。
- **实际包名** = 调用方在请求体里传的 ``package_name``（对方打出来的那个包）。

比较规则（刻意保持最严）：

- 只做首尾空白裁剪，包名按原样比较（**区分大小写**）—— Android 包名本身区分大小写，
  放宽大小写会把两个不同的包当成同一个。
- **不猜**：不用项目编号去拼包名，也不做前缀/后缀之类的模糊匹配。

四种结果：

| 状态 | 含义 | 处理 |
|---|---|---|
| ``match`` | 两边一致 | 既有流程完全不变 |
| ``mismatch`` | 对方打的包名跟项目登记的不一致 | 不发客户群、不写「对方验收中」，只告警管理员群 + 记日志，接口仍回 200 |
| ``skipped`` | 对方没传包名 | 无从校验，不拦截（不打断对方流程），响应里如实标明 |
| ``unverifiable`` | 后台项目没登记包名 | 无从校验，不拦截，告警管理员群去补表 |

本模块只放纯逻辑 + 编排，模板在 ``src/bot/notify_package_templates.py``，
告警通道在 ``src/web/notify_package_alerts.py``。
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

from src.web.notify_package_alerts import (
    alert_package_mismatch,
    alert_package_unverifiable,
)

log = logging.getLogger(__name__)

MATCH = "match"
MISMATCH = "mismatch"
SKIPPED = "skipped"
UNVERIFIABLE = "unverifiable"


@dataclass(frozen=True)
class PackageCheck:
    """一次包名校验的结果。

    Attributes:
        status: MATCH / MISMATCH / SKIPPED / UNVERIFIABLE。
        expected: 后台项目登记的包名（裁剪空白后）。
        actual: 调用方传的包名（裁剪空白后）。
    """

    status: str
    expected: str
    actual: str

    @property
    def passed(self) -> bool:
        return self.status == MATCH


def check_package_name(
    request_package_name: Optional[str], project_package_name: Optional[str]
) -> PackageCheck:
    """比对对方打的包名与项目登记的包名。纯函数，不碰 app / IO。"""
    expected = (project_package_name or "").strip()
    actual = (request_package_name or "").strip()
    if not actual:
        return PackageCheck(SKIPPED, expected, actual)
    if not expected:
        return PackageCheck(UNVERIFIABLE, expected, actual)
    if actual == expected:
        return PackageCheck(MATCH, expected, actual)
    return PackageCheck(MISMATCH, expected, actual)


@dataclass
class GuardOutcome:
    """校验编排的结果。

    Attributes:
        check: 纯比对结果（响应里会带上 ``package_check``）。
        blocked: 需要提前返回给调用方的 200 响应体；没被拦时是 None。
    """

    check: PackageCheck
    blocked: Optional[dict] = None


async def guard_package_name(
    app,
    *,
    project,
    body,
    apk_url: str,
    dedup_key: str,
    matched_by: str,
) -> GuardOutcome:
    """跑一次包名校验；不一致时拦住这次通知（不发客户群、不改状态）。

    拦住时**不回 4xx**：对方流程不该因为我们加了校验就被打断或无意义重试，
    响应体里用 ``package_check=mismatch`` + ``sent=0`` 说明没发出去。
    """
    request_package_name = getattr(body, "package_name", None)
    notify_id = getattr(body, "notify_id", None)
    check = check_package_name(request_package_name, project.package_name)

    if check.status == MATCH:
        return GuardOutcome(check=check)

    if check.status == SKIPPED:
        # 对方没传包名 → 无从校验。照既有流程走，只记一条日志方便观察对方是否开始传。
        log.warning(
            "notify: 调用方没传 package_name，包名未校验 project=%s apk_url=%s",
            project.project_id, apk_url,
        )
        return GuardOutcome(check=check)

    if check.status == UNVERIFIABLE:
        log.warning(
            "notify: 项目表里没有包名，无法校验 project=%s request_package_name=%s",
            project.project_id, check.actual,
        )
        try:
            await alert_package_unverifiable(
                app,
                project=project,
                request_package_name=check.actual,
                apk_url=apk_url,
            )
        except Exception:  # noqa: BLE001 —— 告警失败不能影响通知
            log.exception("notify: 包名无法校验告警失败 project=%s", project.project_id)
        return GuardOutcome(check=check)

    # MISMATCH：包名对不上 → 不发客户群、不写状态，只告警管理员群 + 留日志/审计。
    log.warning(
        "notify: 包名不一致，未发送客户群 project=%s expected=%s actual=%s apk_url=%s",
        project.project_id, check.expected, check.actual, apk_url,
    )
    try:
        alerted = await alert_package_mismatch(
            app,
            project=project,
            request_package_name=check.actual,
            apk_url=apk_url,
        )
    except Exception:  # noqa: BLE001 —— 告警失败也要拦住这次通知
        log.exception("notify: 包名不一致告警失败 project=%s", project.project_id)
        alerted = []
    await _audit(app, project.project_id, dedup_key, notify_id, check, apk_url)

    return GuardOutcome(
        check=check,
        blocked={
            "ok": True,
            "verified": False,
            "package_check": check.status,
            "project_id": project.project_id,
            "project_name": project.project_name,
            "matched_by": matched_by,
            "expected_package_name": check.expected,
            "request_package_name": check.actual,
            "chat_ids": [],
            "sent": 0,
            "failed": 0,
            "admin_alerted": bool(alerted),
            "detail": (
                "package_name mismatch: not sent to customer groups, "
                "project status unchanged"
            ),
        },
    )


async def _audit(app, project_id: str, dedup_key: str, notify_id, check, apk_url) -> None:
    """把这次拦截记进 notify_log（success=0，不影响去重窗口）。失败不影响主流程。"""
    notify_log = getattr(app.state, "notify_log", None)
    if notify_log is None:
        return
    try:
        await asyncio.to_thread(
            notify_log.record,
            dedup_key=dedup_key,
            notify_id=notify_id,
            project_id=project_id,
            chat_id="",
            success=False,
            error=(
                f"package_name mismatch: expected={check.expected} "
                f"actual={check.actual} apk_url={apk_url}"
            )[:500],
        )
    except Exception:  # noqa: BLE001
        log.exception("notify: 包名不一致审计写库失败 project=%s", project_id)
