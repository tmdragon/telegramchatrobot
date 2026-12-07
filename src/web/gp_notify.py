"""创建项目成功后,给 gp-packer-server 发一条「App ID 变更通知」。

触发点:Web 后台 POST /api/projects 把项目写进 Google Sheets 成功之后
(src/web/routes/api.py::post_project)。项目创建成功是既成事实,
通知发不出去**不能**让创建失败 —— 失败只做三件事:
1. 记进 gp_notify_log 表(SQLite,可查"为什么没通知到")
2. 告警管理员群(复用通知接口那套管理员群告警)
3. 打 error 日志

不阻塞创建:通知在后台任务里跑,HTTP 请求不等它。

对方接口(《打包构建接口.md》§ POST /api/v1/notifications):
- 成功 204;400 请求体不合法;403 没有 notifications 授权;413 body 超 64 KiB
- 429 超过每 token 60 次/分钟 → 指数退避重试
"""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from src.gp_packer import GpPackerAuthError, GpPackerError, GpPackerRateLimited
from src.gp_packer_notify import send_notification

log = logging.getLogger(__name__)

# 对方 type 取值:created / modified / deleted / 自定义小写名。
TYPE_CREATED = "created"

# 单次请求超时(秒)。对方在 Cloudflare 后面,10 秒足够。
TIMEOUT = 10.0
# 总尝试次数(含首发)。429/5xx/网络错误会重试,4xx 不重试。
MAX_ATTEMPTS = 3
# 429 退避基数(秒):第 1 次等 1s,第 2 次等 2s。
BACKOFF_BASE = 1.0

# 后台任务句柄:必须持有强引用,否则 asyncio 可能在任务跑完前把它回收掉。
_PENDING: set[asyncio.Task] = set()


def _cfg(app):
    return getattr(app.state, "cfg", None)


def notify_enabled(app) -> bool:
    cfg = _cfg(app)
    return bool(getattr(cfg, "gp_packer_notify_enabled", True))


def kvs_fields(app) -> list[str]:
    cfg = _cfg(app)
    return list(
        getattr(cfg, "gp_packer_notify_kvs_fields", ["project_name", "package_name"]) or []
    )


def message_template(app) -> str:
    cfg = _cfg(app)
    return str(
        getattr(cfg, "gp_packer_notify_message", "checkGPRobot 后台创建项目 {project_id}")
    )


def build_kvs(values: dict, wanted: list[str]) -> dict:
    """按配置挑字段放进 kvs(跳过空值)。对方文档:kvs 只放有意义的字段。"""
    out: dict = {}
    for key in wanted:
        val = (values or {}).get(key)
        if val is None:
            continue
        val = str(val).strip()
        if val:
            out[key] = val
    return out


def build_message(template: str, project_id: str) -> str:
    """message 是自由文本,{project_id} 会被替换;模板为空 = 不带 message。"""
    if not template:
        return ""
    return template.replace("{project_id}", project_id)


def resolve_appid(project_id: str) -> str:
    """我们的项目编号 → 对方的 appid。

    同一套命名空间(对方示例 MZ-M60007 / BMW-730,我们的是 MZ-M60010 / WW-001),
    所以直接用项目编号原样当 appid。
    注意:gp-packer 上少数项目的 appid 带构建后缀(如 TTR-0680(6541B)),
    而我们表里可能是 TTR-0680(6514b) —— 那是"同一个项目的不同构建后缀",
    新建项目还没构建后缀,所以这里不做归一化(归一化逻辑见 src/gp_packer.py)。
    """
    return str(project_id or "").strip()


async def deliver(app, *, project_id: str, values: dict) -> bool:
    """发通知。返回 True = 对方确认收到(204)。"""
    client = getattr(app.state, "gp_packer_client", None)
    if client is None:
        log.info("[gp_notify] gp-packer 未配置 token,跳过通知: %s", project_id)
        return False

    appid = resolve_appid(project_id)
    kvs = build_kvs(values, kvs_fields(app))
    message = build_message(message_template(app), appid)
    payload = {"appid": appid, "type": TYPE_CREATED, "kvs": kvs, "message": message}
    log.info("[gp_notify] 发送通知: %s", payload)

    log_store = getattr(app.state, "gp_notify_log", None)
    last_error: Optional[str] = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            status = await send_notification(
                client,
                appid=appid,
                type=TYPE_CREATED,
                kvs=kvs,
                message=message,
                timeout=TIMEOUT,
            )
            await _record(log_store, project_id, appid, payload, True, status, None)
            log.info("[gp_notify] 通知已送达 %s (HTTP %s)", appid, status)
            return True
        except GpPackerAuthError as e:
            # 401/403/410:token 无效/被撤销/没有 notifications 授权 —— 重试也没用
            last_error = f"auth error: {e}"
            log.error("[gp_notify] %s (project=%s)", last_error, project_id)
            break
        except GpPackerRateLimited as e:
            last_error = f"rate limited: {e}"
            log.warning("[gp_notify] %s (attempt %s/%s)", last_error, attempt, MAX_ATTEMPTS)
        except GpPackerError as e:
            last_error = f"{type(e).__name__}: {e}"
            log.warning("[gp_notify] %s (attempt %s/%s)", last_error, attempt, MAX_ATTEMPTS)
        if attempt < MAX_ATTEMPTS:
            await asyncio.sleep(BACKOFF_BASE * (2 ** (attempt - 1)))

    await _record(log_store, project_id, appid, payload, False, None, last_error)
    await _alert_failure(app, project_id=project_id, error=last_error or "unknown error")
    return False


async def _record(log_store, project_id, appid, payload, success, http_status, error) -> None:
    """落库(同步 SQLite 调用,放到线程里跑,不卡事件循环)。"""
    if log_store is None:
        return
    try:
        await asyncio.to_thread(
            log_store.record,
            project_id=project_id,
            appid=appid,
            type=payload.get("type", ""),
            payload=payload,
            success=success,
            http_status=http_status,
            error=error,
        )
    except Exception:  # noqa: BLE001
        log.exception("[gp_notify] 写通知日志失败")


async def _alert_failure(app, *, project_id: str, error: str) -> None:
    from src.web.notify_alerts import alert_gp_notify_failed

    try:
        await alert_gp_notify_failed(app, project_id=project_id, error=error)
    except Exception:  # noqa: BLE001
        log.exception("[gp_notify] 管理员群告警发送失败")


async def _run(app, *, project_id: str, values: dict) -> None:
    try:
        await deliver(app, project_id=project_id, values=values)
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        log.exception("[gp_notify] 通知任务异常: %s", project_id)


def schedule_project_created_notify(app, *, project_id: str, values: dict) -> Optional[asyncio.Task]:
    """项目创建成功后调度一条通知(不阻塞创建请求)。

    Returns:
        后台任务句柄;没发(未启用/未配置)时返回 None。
    """
    if not notify_enabled(app):
        log.info("[gp_notify] 通知功能已关闭,跳过: %s", project_id)
        return None
    if getattr(app.state, "gp_packer_client", None) is None:
        # 没配 gp-packer token → 发不出去,如实返回"没发",别报 scheduled
        log.info("[gp_notify] gp-packer 未配置 token,跳过通知: %s", project_id)
        return None
    try:
        task = asyncio.create_task(_run(app, project_id=project_id, values=values))
    except RuntimeError:
        # 没有运行中的事件循环(比如在同步上下文里调用)——不影响项目创建
        log.warning("[gp_notify] 没有事件循环,跳过通知: %s", project_id)
        return None
    _PENDING.add(task)
    task.add_done_callback(_PENDING.discard)
    return task
