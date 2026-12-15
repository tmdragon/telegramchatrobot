"""详情页「VPS 机器」的登录体验 —— 模板静态核对（不跑浏览器）。

对应的三处改动：
1. 保存（bind/unbind）遇到 401 直接跳 `/review/login?next=<当前页>`，不再只写一行字；
2. 加载时用只读接口探测登录态，未登录就把「保存」置灰并显示「去登录」；
3. unbind 必须检查 `response.ok`，失败就中止，不再继续发 bind（否则会拿到误导人的 409）。

静态断言是回归护栏：以后有人把这几段改回去，这里会红。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
TEMPLATE = ROOT / "src" / "web" / "templates" / "project_detail.html"
CSS = ROOT / "src" / "web" / "static" / "css" / "app.css"
TEXT = TEMPLATE.read_text(encoding="utf-8")


def test_login_link_exists_and_is_hidden_by_default():
    assert 'id="vps-bind-login" href="/review/login" hidden>去登录</a>' in TEXT


def test_401_redirects_to_login_page_with_next():
    assert ("'/review/login?next=' + encodeURIComponent("
            "window.location.pathname + window.location.search)") in TEXT
    assert "window.location.href = loginUrl" in TEXT
    # 旧的「只写一行字」提示（会被反代 Basic 弹窗盖住）已经不在保存路径上
    assert "需要先登录：请到「提审工作台」登录后再绑定。" not in TEXT


def test_login_state_probe_greys_out_save():
    assert "'/api/vps/projects/' + encodeURIComponent(projectId) + '/machines'" in TEXT
    assert "if (response.status === 401) markLoggedOut();" in TEXT
    assert "save.disabled = true;" in TEXT
    assert "loginLink.hidden = false;" in TEXT


def test_unbind_checks_response_ok():
    assert "const unbind = await fetch(" in TEXT
    assert "if (!unbind.ok) {" in TEXT


def test_save_button_has_disabled_style():
    assert ".vps-bind__row button:disabled" in CSS.read_text(encoding="utf-8")
