"""管理员群告警模板测试：内容齐全 + MarkdownV2 安全。"""
from __future__ import annotations

from datetime import datetime, timezone

from src.bot.notify_templates import (
    render_ad_conflict_alert,
    render_unmatched_alert,
)

NOW = datetime(2026, 12, 7, 15, 6, tzinfo=timezone.utc)


def test_unmatched_alert_contains_identifiers():
    text = render_unmatched_alert(
        project_id="ZZZ-999",
        package_name=None,
        apk_url="https://x/y.apk",
        now=NOW,
    )
    assert "通知未匹配到项目" in text
    assert "ZZZ-999" in text
    assert "https://x/y.apk" in text
    assert "没有发到任何客户群" in text


def test_ad_conflict_alert_shows_both_ad_values():
    text = render_ad_conflict_alert(
        project_id="WW-001",
        project_name="塔防",
        sheet_ad_info="tk_abc123",
        request_ad_info="wrong_key",
        now=NOW,
    )
    assert "AD 信息冲突" in text
    assert "tk_abc123" in text
    assert "wrong_key" in text
    assert "WW-001" in text


def test_ad_conflict_alert_has_no_double_asterisk():
    """MarkdownV2 里 ** 不是合法加粗写法，会让整条消息解析失败。"""
    text = render_ad_conflict_alert(
        project_id="WW-001",
        project_name="塔防",
        sheet_ad_info="tk_abc123",
        request_ad_info="wrong_key",
        now=NOW,
    )
    assert "**" not in text


def test_alert_templates_escape_reserved_chars_in_free_text():
    """自由文本里的保留字符必须转义，否则 Telegram 拒收整条告警。"""
    text = render_ad_conflict_alert(
        project_id="WW-001",
        project_name="BetGo-Combo (Seven).v2",
        sheet_ad_info="tk_abc123",
        request_ad_info="wrong_key",
        now=NOW,
    )
    assert "BetGo\\-Combo \\(Seven\\)\\.v2" in text
