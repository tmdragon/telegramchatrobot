"""定位运行环境（本地开发机 / 生产服务器）的路径。

两种布局：

| | 代码目录 | 配置目录 | 凭据 |
|---|---|---|---|
| 本地开发机 | 工作树或仓库根 | 同上 `config/` | `data/credentials/gcp-sa.json` |
| 生产服务器 | `/opt/checkgprobot` | `/etc/checkgprobot/` | `/etc/checkgprobot/gcp-sa.json` |

服务器上没有 Windows 路径，所以脚本不能把路径写死 —— 用这个模块探测。
"""
from __future__ import annotations

import os
from pathlib import Path

SERVER_APP_DIR = Path("/opt/checkgprobot")
SERVER_ETC_DIR = Path("/etc/checkgprobot")

# 本地开发机：工作树里没有 gitignored 的 config/，真实配置在主仓库。
# （工作树是 feature 分支的独立目录，config/secrets.yaml 不会跟过来）
LOCAL_MAIN_REPO = Path(r"D:\soft\checkGPRobot\.spyproject")


def _first_existing(*candidates: Path) -> Path | None:
    for c in candidates:
        if c.exists():
            return c
    return None


def is_server() -> bool:
    """当前是否在生产服务器上跑。"""
    return SERVER_ETC_DIR.is_dir() or SERVER_APP_DIR.is_dir()


def app_dir() -> Path:
    """代码目录。服务器上优先 /opt/checkgprobot，否则用脚本所在的仓库根。"""
    if SERVER_APP_DIR.is_dir():
        return SERVER_APP_DIR
    # scripts/ 的上一级就是仓库根
    return Path(__file__).resolve().parents[1]


def etc_dir() -> Path:
    """配置目录。服务器上是 /etc/checkgprobot，否则是仓库根下的 config/。"""
    if SERVER_ETC_DIR.is_dir():
        return SERVER_ETC_DIR
    return app_dir() / "config"


def secrets_path() -> Path:
    """secrets.yaml 路径。

    优先级：服务器 /etc/checkgprobot/ → 工作树 config/ → 主仓库 config/。
    """
    candidates = [
        SERVER_ETC_DIR / "secrets.yaml",
        app_dir() / "config" / "secrets.yaml",
        LOCAL_MAIN_REPO / "config" / "secrets.yaml",
    ]
    found = _first_existing(*candidates)
    return found or candidates[-1]


def sheets_path() -> Path:
    """sheets.yaml 路径。"""
    candidates = [
        SERVER_ETC_DIR / "sheets.yaml",
        app_dir() / "config" / "sheets.yaml",
        LOCAL_MAIN_REPO / "config" / "sheets.yaml",
    ]
    found = _first_existing(*candidates)
    return found or candidates[-1]


def scheduler_path() -> Path | None:
    """scheduler.yaml 路径（找不到就返回 None）。"""
    return _first_existing(
        SERVER_ETC_DIR / "scheduler.yaml",
        app_dir() / "config" / "scheduler.yaml",
        LOCAL_MAIN_REPO / "config" / "scheduler.yaml",
    )


def credentials_path() -> Path:
    """GCP service account JSON 路径。"""
    return _first_existing(
        SERVER_ETC_DIR / "gcp-sa.json",
        app_dir() / "data" / "credentials" / "gcp-sa.json",
        LOCAL_MAIN_REPO / "data" / "credentials" / "gcp-sa.json",
    ) or (SERVER_ETC_DIR / "gcp-sa.json")


def describe() -> str:
    """一行描述当前环境，方便日志/报错时定位。"""
    env = "服务器" if is_server() else "本地"
    return (f"[{env}] app={app_dir()} etc={etc_dir()} "
            f"secrets={secrets_path()} sheets={sheets_path()}")


def use_server_config(cfg) -> None:
    """把 cfg 里的 SA 路径纠正成当前环境实际的路径。

    服务器的 secrets.yaml 里写的是绝对路径 /etc/checkgprobot/gcp-sa.json，
    本地写的是相对路径 data/credentials/gcp-sa.json（相对仓库根）。
    """
    cred = credentials_path()
    if not cred.exists():
        return
    cfg.google_service_account_json = cred
    # gspread/Google SDK 会按 CWD 解析相对路径 —— 切到 app 目录保证一致
    try:
        os.chdir(app_dir())
    except OSError:
        pass
