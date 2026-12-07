"""通知消息模板测试：字段齐全 + MarkdownV2 不炸。"""
from __future__ import annotations

from datetime import datetime, timezone

from src.bot.notify_templates import machine_text, render_notify_message


def _render(**over):
    kwargs = dict(
        project_id="WW-001",
        project_name="塔防",
        package_name="com.gggame.towerup",
        apk_url="https://cdn.example.com/app.apk",
        ad_info="tk_abc123",
        machine_configured=True,
        now=datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc),
    )
    kwargs.update(over)
    return render_notify_message(**kwargs)


def test_message_contains_all_required_fields():
    text = _render()
    assert "WW-001" in text
    assert "塔防" in text
    assert "com.gggame.towerup" in text
    assert "https://cdn.example.com/app.apk" in text
    assert "tk_abc123" in text
    assert "已完成" in text


def test_machine_not_configured_text():
    text = _render(machine_configured=False)
    assert "未完成" in text


def test_machine_unknown_text():
    assert machine_text(None) == "— 未知"
    text = _render(machine_configured=None)
    assert "未知" in text


def test_missing_fields_render_placeholder():
    text = _render(project_name=None, package_name=None, ad_info=None)
    assert "（未命名）" in text
    assert "—" in text


def test_markdown_v2_reserved_chars_are_escaped():
    """项目名带 . - 等保留字符时必须转义，否则 Telegram 拒收整条消息。"""
    text = _render(project_name="BetGo-Combo (Seven).v2")
    assert "BetGo\\-Combo \\(Seven\\)\\.v2" in text


def test_url_dot_is_not_escaped_inside_code_entity():
    """代码实体里 . 是合法的，不能被转义成 com\\.example。"""
    text = _render()
    assert "cdn.example.com/app.apk" in text


def test_extra_note_is_rendered():
    text = _render(extra_note="第三版包")
    assert "备注" in text
    assert "第三版包" in text
