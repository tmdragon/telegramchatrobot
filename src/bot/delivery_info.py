"""投放信息（/info）的取数与渲染。

手动 `/info` 命令与「已上架通报发出后自动发送投放信息」共用这一套字段定义与
渲染格式，避免两条链路各写一份、日后漂移。

渲染结果是**纯文本**（不是 MarkdownV2）：字段值里的 `.` `:` `(` 等都是
MarkdownV2 保留字符，带 parse_mode 发会被 Telegram 拒收。
"""
from __future__ import annotations

from typing import Any

# 期望字段：(recognized_as, 中文名)。顺序即输出顺序。
EXPECTED_FIELDS: tuple[tuple[str, str], ...] = (
    ("project_id", "项目编号"),
    ("package_name", "包名"),
    ("class_name", "类名"),
    ("sha1", "SHA-1"),
    ("sha256", "SHA-256"),
    ("hash_value", "hash值"),
    ("privacy_policy", "隐私政策"),
    ("store_url", "投放地址"),
)

# 渲染用的 label（用户原样：包名/类名中间补空格对齐；SHA-256 的冒号后无空格）
_RENDER_LABELS: tuple[tuple[str, str], ...] = (
    ("项目编号:", "project_id"),
    ("包       名:", "package_name"),
    ("类       名:", "class_name"),
    ("SHA-1    :", "sha1"),
    ("SHA-256:", "sha256"),
    ("hash值   :", "hash_value"),
    ("隐私政策:", "privacy_policy"),
    ("投放地址:", "store_url"),
)


def collect_fields(project: Any) -> dict[str, str]:
    """从 project.sheets[*].fields[*].recognized_as 取值。

    每个 recognized_as 取第一个非空值（多 sheet 合并时先到先得）。
    """
    found: dict[str, str] = {}
    for sv in getattr(project, "sheets", None) or []:
        for f in getattr(sv, "fields", None) or []:
            if f.recognized_as and f.value and f.recognized_as not in found:
                found[f.recognized_as] = str(f.value).strip()
    return found


def missing_fields(found: dict[str, str]) -> list[tuple[str, str]]:
    """返回缺失的 (recognized_as, 中文名) 列表（按 EXPECTED_FIELDS 顺序）。"""
    return [(key, label) for key, label in EXPECTED_FIELDS if not found.get(key)]


def missing_labels(missing: list[tuple[str, str]]) -> str:
    """缺失项的中文名，逗号分隔（用于报错文案）。"""
    return ", ".join(label for _, label in missing)


def render_delivery_info(project_id: str, found: dict[str, str]) -> str:
    """渲染投放信息块（纯文本）。调用方保证 EXPECTED_FIELDS 都齐。"""
    sep = "--------------------" + f"{project_id}项目投放信息如下" + "--------------------"
    footer = "----------------------------------------------------------"
    lines = [sep]
    for label, key in _RENDER_LABELS:
        lines.append(f"{label}{found[key]}")
    lines.append(footer)
    return "\n".join(lines)


def render_missing_message(project_id: str, missing: list[tuple[str, str]]) -> str:
    """字段缺失时的文案（手动 /info 用；自动发送链路用管理群告警文案）。"""
    return (
        f"{project_id} 项目投放信息提取失败\n"
        f"缺失 {missing_labels(missing)} 信息，请补充"
    )
