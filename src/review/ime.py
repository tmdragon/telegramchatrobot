"""输入法前置检查：往 VPS 敲业务命令之前，先确认那台机器没有中文输入法。

**为什么**（2026-12-11，MD-0854 排查）：战斧云网页远程桌面不转发 ``keyboard.type()`` 的
Shift 修饰（见 :mod:`src.review.typing`），而中文输入法会进一步吃掉带 Shift 的字符之后的
字母、把回车吞进组合里。机器上只要还留着中文输入法，命令被敲错的概率就明显变高。所以固定
加这一步：**有中文就移除、只保留英文；没有就什么都不改**（不要无谓地重写语言列表）。

**怎么知道结果**：不读屏、不 OCR。VPS 上的 PowerShell 自己查完语言列表，用 ``curl.exe`` 把
结果 POST 回后台（一次性 HMAC 令牌、绑单个任务；路由在
``src/web/routes/review_vps_report.py``）。命令本身由
``RemoteDesktop.type_command`` 统一转发到 :func:`src.review.typing.type_text`，
**不使用 ``keyboard.type``**。

**判定口径**：``Get-WinUserLanguageList`` 的 ``LanguageTag`` 里只要有以 ``zh`` 开头的
（``zh-CN`` / ``zh-Hans-CN`` / ``zh-TW`` …）就算「有中文输入法」。移除沿用 2026-12-11 在
VPS-010 上人工执行过的命令 ``Set-WinUserLanguageList -LanguageList en-US -Force``；
人工恢复用 ``Set-WinUserLanguageList -LanguageList zh-CN,en-US -Force``。

第三方输入法（搜狗等，不在用户语言列表里）不在本步骤的检测范围内。

本模块只负责「敲什么命令」和「怎么判」，等回执、失败处置在 :mod:`src.review.vps_ops`。
"""
from __future__ import annotations

# 移除时把语言列表收敛成这一项（与 2026-12-11 在 VPS-010 上人工执行的命令一致）。
ENGLISH_ONLY = "en-US"
# LanguageTag 以此开头即视为中文输入法。
CHINESE_PREFIX = "zh"

# PowerShell：把当前用户的语言列表取成一串逗号分隔的 LanguageTag。
_LIST_LANGS = "(Get-WinUserLanguageList | ForEach-Object { $_.LanguageTag }) -join ','"


def parse_langs(raw: str) -> list[str]:
    """``"zh-CN,en-US"`` → ``["zh-CN", "en-US"]``；空串/None → ``[]``。"""
    return [tag.strip() for tag in str(raw or "").split(",") if tag.strip()]


def has_chinese(raw: str) -> bool:
    """语言列表里有没有中文（``LanguageTag`` 以 ``zh`` 开头，大小写不敏感）。"""
    return any(tag.lower().startswith(CHINESE_PREFIX) for tag in parse_langs(raw))


def _curl(token: str, url: str, *data_args: str) -> str:
    """一条回传用的 curl。``data_args`` 是已经带好 ``-d`` 的参数字符串。"""
    fields = "".join(f" {item}" for item in data_args)
    return (
        "curl.exe -sS -o NUL -X POST "
        f"-H 'X-Vps-Report-Token: {token}'{fields} '{url}'"
    )


def _wrap(*, body: str, token: str, url: str, extra: tuple[str, ...], failure: str) -> str:
    """成功走 ``langs=`` 回传，抛异常就回一条 ``error=``（不让后台干等）。"""
    ok = _curl(token, url, "-d ('langs='+$l)", *extra)
    bad = _curl(token, url, f"-d 'error={failure}'")
    return f"$ErrorActionPreference='Stop'; try {{ {body} {ok} }} catch {{ {bad} }}"


def check_command(*, token: str, url: str) -> str:
    """只读：查语言列表并回传。**这条命令绝不改任何东西。**"""
    return _wrap(
        body=f"$l={_LIST_LANGS};",
        token=token,
        url=url,
        extra=(),
        failure="ime_check_failed",
    )


def remove_command(*, token: str, url: str) -> str:
    """写：把语言列表改成只有英文，再把改完之后的列表回传（用来确认真的删掉了）。"""
    return _wrap(
        body=(
            f"Set-WinUserLanguageList -LanguageList {ENGLISH_ONLY} -Force; "
            f"$l={_LIST_LANGS};"
        ),
        token=token,
        url=url,
        extra=("-d 'removed=1'",),
        failure="ime_remove_failed",
    )
