"""提审自动化新增的配置项：默认值、secrets.yaml 读取、env 覆盖。"""
from pathlib import Path

import pytest
import yaml

from src.config import load_config


def _write(tmp_path: Path, secrets: dict) -> tuple[Path, Path]:
    secrets_path = tmp_path / "secrets.yaml"
    sheets_path = tmp_path / "sheets.yaml"
    base = {
        "google_service_account_json": "data/credentials/gcp-sa.json",
        "telegram_bot_token": "REPLACE",
        "admin_chat_id": "1",
    }
    base.update(secrets)
    secrets_path.write_text(yaml.safe_dump(base, allow_unicode=True), encoding="utf-8")
    sheets_path.write_text(yaml.safe_dump({"spreadsheets": []}), encoding="utf-8")
    return secrets_path, sheets_path


def test_defaults_are_off(tmp_path, monkeypatch):
    for name in (
        "CHECKGPROBOT_REVIEW_WORKER_ENABLED",
        "CHECKGPROBOT_REVIEW_CALLBACK_BASE_URL",
        "CHECKGPROBOT_REVIEW_VPS_REPORT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    secrets_path, sheets_path = _write(tmp_path, {})
    cfg = load_config(secrets_path, sheets_path)
    # 默认必须关：没装 Playwright 的服务器不该因此报错。
    assert cfg.review_worker_enabled is False
    assert cfg.review_callback_base_url == ""
    assert cfg.review_vps_report_secret == ""


def test_reads_from_secrets_yaml(tmp_path, monkeypatch):
    for name in (
        "CHECKGPROBOT_REVIEW_WORKER_ENABLED",
        "CHECKGPROBOT_REVIEW_CALLBACK_BASE_URL",
        "CHECKGPROBOT_REVIEW_VPS_REPORT_SECRET",
    ):
        monkeypatch.delenv(name, raising=False)
    secrets_path, sheets_path = _write(tmp_path, {
        "review_worker_enabled": True,
        "review_callback_base_url": "https://gplove.me",
        "review_vps_report_secret": "s" * 32,
    })
    cfg = load_config(secrets_path, sheets_path)
    assert cfg.review_worker_enabled is True
    assert cfg.review_callback_base_url == "https://gplove.me"
    assert cfg.review_vps_report_secret == "s" * 32


@pytest.mark.parametrize("raw,expected", [
    ("1", True), ("true", True), ("YES", True), ("on", True),
    ("0", False), ("false", False), ("no", False),
])
def test_env_overrides_yaml_for_enabled(tmp_path, monkeypatch, raw, expected):
    monkeypatch.setenv("CHECKGPROBOT_REVIEW_WORKER_ENABLED", raw)
    secrets_path, sheets_path = _write(tmp_path, {"review_worker_enabled": not expected})
    cfg = load_config(secrets_path, sheets_path)
    assert cfg.review_worker_enabled is expected


def test_empty_env_falls_back_to_yaml(tmp_path, monkeypatch):
    """空字符串按「没设」处理（与 _env 的既有约定一致），所以 yaml 说了算。"""
    monkeypatch.setenv("CHECKGPROBOT_REVIEW_WORKER_ENABLED", "")
    secrets_path, sheets_path = _write(tmp_path, {"review_worker_enabled": True})
    cfg = load_config(secrets_path, sheets_path)
    assert cfg.review_worker_enabled is True


def test_env_overrides_yaml_for_strings(tmp_path, monkeypatch):
    monkeypatch.setenv("CHECKGPROBOT_REVIEW_CALLBACK_BASE_URL", "https://from-env.example")
    monkeypatch.setenv("CHECKGPROBOT_REVIEW_VPS_REPORT_SECRET", "e" * 32)
    secrets_path, sheets_path = _write(tmp_path, {
        "review_callback_base_url": "https://from-yaml.example",
        "review_vps_report_secret": "y" * 32,
    })
    cfg = load_config(secrets_path, sheets_path)
    assert cfg.review_callback_base_url == "https://from-env.example"
    assert cfg.review_vps_report_secret == "e" * 32
