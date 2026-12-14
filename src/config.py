"""配置加载。

secrets.yaml: 敏感信息（不进 git）
sheets.yaml: 业务配置（公开）
环境变量: 在 systemd / Docker 部署时覆盖 YAML 中的敏感字段。
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml


@dataclass
class SpreadsheetConfig:
    id: str
    name: str
    role: str


@dataclass
class AppConfig:
    google_service_account_json: Path
    telegram_bot_token: str
    admin_chat_id: str
    ui_port: int
    ui_bind: str
    spreadsheets: list[SpreadsheetConfig] = field(default_factory=list)
    # 播报 / UI 显示用的时区（IANA 名，如 "Asia/Shanghai"；默认 UTC）
    display_timezone: str = "UTC"
    # gp-packer-server 配置：env 优先，未配置时 token/base_url 为空,
    # main.py 检测到空 token 时不构造 GpPackerClient,路由层 503。
    gp_packer_token: str = ""
    gp_packer_base_url: str = "https://gp.theluckypatti.com"
    # 对外 KEY 查询接口(/api/v1)的全局 KEY。空 = 不注册该路由(外部访问不到)。
    # 环境变量 CHECKGPROBOT_PUBLIC_API_KEY 优先于 secrets.yaml。
    public_api_key: str = ""
    # 通知接口(/api/v1/notify/project)的 KEY。跟查询接口分开一把:
    # 查询只读,通知会往客户群发消息,权限级别不同。
    # 空 = 不注册该路由(外部访问 404)。
    notify_api_key: str = ""
    # 通知去重窗口(秒):同一 dedup_key 在窗口内成功发过就跳过。
    notify_dedup_window_seconds: int = 600
    # --- gp-packer-server 的「App ID 变更通知」---
    # 创建项目成功后,后台自动给对方发一条 POST /api/v1/notifications。
    # 复用 gp_packer_token(同一把 Bearer token);发失败不影响项目创建。
    gp_packer_notify_enabled: bool = True
    # kvs 里放哪些字段(只放有值的)。对方文档:kvs 只放变化的字段,没有就 {}。
    gp_packer_notify_kvs_fields: list[str] = field(
        default_factory=lambda: ["project_name", "package_name"]
    )
    # message 自由文本模板,{project_id} 会被替换;空 = 不带 message。
    gp_packer_notify_message: str = "checkGPRobot 后台创建项目 {project_id}"
    # Review API key for same-origin workflow mutations/reads.
    review_api_key: str = ""
    # 提审自动化 worker：默认关。开了才注册定时任务，服务器上还要装 Playwright + Chromium。
    review_worker_enabled: bool = False
    # VPS 回调用哪个公网地址（VPS 上的 curl 要能直连），例如 https://gplove.me
    review_callback_base_url: str = ""
    # VPS 回执的一次性令牌密钥；空 = 回传接口一律 401、worker 不发命令。
    review_vps_report_secret: str = ""

    def get_spreadsheet_by_role(self, role: str) -> SpreadsheetConfig | None:
        """按 role 查 spreadsheet 配置;不存在返回 None。"""
        return next((s for s in self.spreadsheets if s.role == role), None)


def _read_yaml(path: Path) -> dict:
    if not path.exists():
        raise FileNotFoundError(f"Config file not found: {path}")
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _env(name: str) -> str | None:
    """返回去掉首尾空白的环境变量值;未设置或为空字符串时返回 None."""
    val = os.environ.get(name)
    if val is None:
        return None
    val = val.strip()
    return val if val else None


def _env_bool(name: str, default: bool) -> bool:
    """环境变量里的布尔开关:1/true/yes/on = True,0/false/no/off = False,其余用默认值."""
    raw = os.environ.get(name)
    if raw is None:
        return bool(default)
    raw = raw.strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off"):
        return False
    return bool(default)


def write_scheduler_config(path: Path, cfg: BroadcastConfig) -> None:
    """把 BroadcastConfig 原子写到 scheduler.yaml(带 .bak 备份)。

    流程:
    1. 备份原文件(.bak)
    2. 序列化 cfg → dict → yaml
    3. 写入新文件
    4. 反序列化验证可读(yaml.safe_load 不抛错)
    """
    import shutil
    from io import StringIO
    if path.exists():
        shutil.copy2(path, path.with_suffix(path.suffix + ".bak"))
    data = _broadcast_config_to_dict(cfg)
    buf = StringIO()
    yaml.safe_dump(data, buf, allow_unicode=True, sort_keys=False)
    path.write_text(buf.get_value(), encoding="utf-8")
    # 验证
    with path.open("r", encoding="utf-8") as f:
        yaml.safe_load(f)


def _broadcast_config_to_dict(cfg: BroadcastConfig) -> dict:
    """BroadcastConfig → dict(只持久化跟 broadcast 相关的字段)。"""
    return {
        "broadcast": {
            "times": list(cfg.times),
            "weekdays_only": cfg.weekdays_only,
            "skip_if_no_change": cfg.skip_if_no_change,
            "per_status_thresholds": dict(cfg.per_status_thresholds),
            "admin_broadcast_chats": list(cfg.admin_broadcast_chats),
            # 管理群副本 / 新建通知开关：不写回去的话，网页端保存过一次配置就会被抹掉。
            "admin_status_copy_enabled": bool(
                getattr(cfg, "admin_status_copy_enabled", False)
            ),
            "refresh_interval_minutes": cfg.refresh_interval_minutes,
            "stuck_status_hours": dict(cfg.stuck_status_hours),
            "store_monitor_interval_minutes": cfg.store_monitor_interval_minutes,
            "store_monitor_min_hours": cfg.store_monitor_min_hours,
            "store_monitor_max_hours": cfg.store_monitor_max_hours,
            "store_monitor_proxy_url": cfg.store_monitor_proxy_url,
            "online_check_interval_hours": cfg.online_check_interval_hours,
            "online_check_max_attempts": cfg.online_check_max_attempts,
            "online_check_retry_interval_minutes": cfg.online_check_retry_interval_minutes,
            "online_check_proxy_api_url": cfg.online_check_proxy_api_url,
            "online_check_default_country": cfg.online_check_default_country,
        }
    }


def load_config(secrets_path: Path, sheets_path: Path) -> AppConfig:
    secrets = _read_yaml(secrets_path)
    sheets = _read_yaml(sheets_path)

    # 优先级: GOOGLE_APPLICATION_CREDENTIALS > CHECKGPROBOT_GOOGLE_SA_JSON > YAML
    sa_json = (
        _env("GOOGLE_APPLICATION_CREDENTIALS")
        or _env("CHECKGPROBOT_GOOGLE_SA_JSON")
        or secrets["google_service_account_json"]
    )

    return AppConfig(
        google_service_account_json=Path(sa_json),
        telegram_bot_token=(
            _env("CHECKGPROBOT_TELEGRAM_BOT_TOKEN")
            or secrets["telegram_bot_token"]
        ),
        admin_chat_id=str(
            _env("CHECKGPROBOT_ADMIN_CHAT_ID") or secrets["admin_chat_id"]
        ),
        ui_port=int(
            _env("CHECKGPROBOT_UI_PORT") or secrets.get("ui_port", 80)
        ),
        ui_bind=(
            _env("CHECKGPROBOT_UI_BIND") or secrets.get("ui_bind", "127.0.0.1")
        ),
        spreadsheets=[
            SpreadsheetConfig(id=s["id"], name=s["name"], role=s["role"])
            for s in sheets.get("spreadsheets", [])
        ],
        display_timezone=(
            _env("CHECKGPROBOT_DISPLAY_TIMEZONE")
            or secrets.get("display_timezone", "UTC")
        ),
        # gp-packer:env 优先,secrets.yaml 兑底
        gp_packer_token=(
            _env("CHECKGPROBOT_GP_PACKER_TOKEN")
            or secrets.get("gp_packer_token", "")
        ),
        gp_packer_base_url=(
            _env("CHECKGPROBOT_GP_PACKER_BASE_URL")
            or secrets.get("gp_packer_base_url", "https://gp.theluckypatti.com")
        ),
        # 对外 API KEY:env 优先,secrets.yaml 兜底
        public_api_key=(
            _env("CHECKGPROBOT_PUBLIC_API_KEY")
            or secrets.get("public_api_key", "")
        ),
        notify_api_key=(
            _env("CHECKGPROBOT_NOTIFY_API_KEY")
            or secrets.get("notify_api_key", "")
        ),
        notify_dedup_window_seconds=int(
            _env("CHECKGPROBOT_NOTIFY_DEDUP_WINDOW_SECONDS")
            or secrets.get("notify_dedup_window_seconds", 600)
        ),
        # gp-packer 的 App ID 变更通知:env 优先,secrets.yaml 兜底
        gp_packer_notify_enabled=_env_bool(
            "CHECKGPROBOT_GP_PACKER_NOTIFY_ENABLED",
            secrets.get("gp_packer_notify_enabled", True),
        ),
        gp_packer_notify_kvs_fields=list(
            secrets.get("gp_packer_notify_kvs_fields", ["project_name", "package_name"])
            or []
        ),
        gp_packer_notify_message=str(
            secrets.get("gp_packer_notify_message", "checkGPRobot 后台创建项目 {project_id}")
            if _env("CHECKGPROBOT_GP_PACKER_NOTIFY_MESSAGE") is None
            else _env("CHECKGPROBOT_GP_PACKER_NOTIFY_MESSAGE")
        ),
        review_api_key=(
            _env("CHECKGPROBOT_REVIEW_API_KEY")
            or secrets.get("review_api_key", "")
        ),
        review_worker_enabled=(
            (_env("CHECKGPROBOT_REVIEW_WORKER_ENABLED") or "").lower()
            in {"1", "true", "yes", "on"}
            if _env("CHECKGPROBOT_REVIEW_WORKER_ENABLED") is not None
            else bool(secrets.get("review_worker_enabled", False))
        ),
        review_callback_base_url=(
            _env("CHECKGPROBOT_REVIEW_CALLBACK_BASE_URL")
            or secrets.get("review_callback_base_url", "")
        ),
        review_vps_report_secret=(
            _env("CHECKGPROBOT_REVIEW_VPS_REPORT_SECRET")
            or secrets.get("review_vps_report_secret", "")
        ),
    )