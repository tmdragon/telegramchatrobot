"""rename-project.js 单测(node 跑 ES module)。

改号是不可逆的跨表操作，确认对话框必须把"改了什么、没改什么"说清楚，
否则用户是在盲操作一个跨 5 处写入的操作。
"""
import json
import shutil
import subprocess
from pathlib import Path

import pytest


NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="需要 node 才能跑 JS 测试")

STATIC_DIR = Path(__file__).resolve().parent.parent / "src" / "web" / "static"


def _build_message(old_id: str, new_id: str) -> str:
    """在 node 里调用 buildRenameConfirmMessage,返回消息文本。"""
    url = (STATIC_DIR / "js" / "rename-project.js").as_posix()
    script = f"""
import {{ buildRenameConfirmMessage }} from 'file:///{url}';
console.log(JSON.stringify({{ msg: buildRenameConfirmMessage({json.dumps(old_id)}, {json.dumps(new_id)}) }}));
"""
    result = subprocess.run(
        ["node", "--input-type=module", "-e", script],
        input=json.dumps({}),
        capture_output=True, text=True, encoding="utf-8", timeout=10,
    )
    if result.returncode != 0:
        raise RuntimeError(f"node failed: {result.stderr}")
    return json.loads(result.stdout)["msg"]


def test_confirm_message_shows_old_and_new_id():
    """确认语里必须同时出现旧编号和新编号 —— 用户要能核对改成了什么。"""
    msg = _build_message("OLD-001", "NEW-001")
    assert "OLD-001" in msg
    assert "NEW-001" in msg


def test_confirm_message_lists_what_changes():
    """要说清会改哪些地方（项目表、对账表、群映射表）。"""
    msg = _build_message("OLD-001", "NEW-001")
    assert "项目表" in msg
    assert "对账表" in msg
    assert "群映射表" in msg


def test_confirm_message_says_history_is_not_migrated():
    """必须提醒历史记录不迁移 —— 否则用户以为「停留时长」也会保留。"""
    msg = _build_message("OLD-001", "NEW-001")
    assert "不会跟着迁移" in msg


def test_detail_page_wires_rename_module():
    """详情页要加载改号模块 —— 按钮在页面上但没接上事件是最坑的失败方式。"""
    bootstrap = (STATIC_DIR / "js" / "page-bootstrap.js").read_text(encoding="utf-8")
    assert "rename-project.js" in bootstrap
