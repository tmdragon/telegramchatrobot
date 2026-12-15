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

**判定口径（2026-12-14 加固）**：两条都算「有中文输入法」——

1. ``Get-WinUserLanguageList`` 的 ``LanguageTag`` 以 ``zh`` 开头（``zh-CN`` / ``zh-Hans-CN`` …）；
2. 任一语言项的 ``InputMethodTips`` 里带中文键盘布局编号（简中 ``0804``、繁中台湾 ``0404``、
   繁中香港 ``0c04``、新加坡 ``1004``）。**第三方输入法**（搜狗、QQ 拼音等）虽然不在用户语言
   列表里，但它们的 TIP 会挂在某个语言项下（例如 ``E0200804``），这一条能抓到。

仍然抓不到的：既不在用户语言列表、也没挂任何语言项 TIP 的全局第三方输入法。那种只能靠人工
到机器上清，本步骤会在报告里明确写出这一残留风险。

**命令为什么长这样**：链接和令牌各只出现一次（放进 ``$u`` / ``$h``），成功与失败两条路共用
同一个 ``curl.exe``——比「try 里一条 curl、catch 里再一条」短三分之一，敲进 VPS 的时间也短，
被输入法吞字符的机会就少。全部字符都能被 :func:`src.review.typing.key_for` 认出来。

**移除后的复核**：不在本模块做，由 :meth:`src.review.vps_ops.VpsOps.ensure_english_ime`
**另外再敲一次只读检查**确认——不采信移除命令自己的回报。

人工恢复用 ``Set-WinUserLanguageList -LanguageList zh-CN,en-US -Force``。
"""
from __future__ import annotations

# 移除时把语言列表收敛成这一项（与 2026-12-11 在 VPS-010 上人工执行的命令一致）。
ENGLISH_ONLY = "en-US"
# LanguageTag 以此开头即视为中文输入法。
CHINESE_PREFIX = "zh"
# 中文键盘布局 / TIP 里的语言标识（十六进制）。第三方输入法会把它们编进自己的 TIP。
CHINESE_LAYOUT_IDS = ("0804", "0404", "0c04", "1004")

# PowerShell：把语言列表与输入法 TIP 各取成一串逗号分隔的字符串。
_LIST_LANGS = "($w|%{$_.LanguageTag})-join','"
_LIST_TIPS = "($w|%{$_.InputMethodTips})-join','"


def parse_langs(raw: str) -> list[str]:
    """``"zh-CN,en-US"`` → ``["zh-CN", "en-US"]``；空串/None → ``[]``。"""
    return [tag.strip() for tag in str(raw or "").split(",") if tag.strip()]


def parse_tips(raw: str) -> list[str]:
    """``"0804:00000409,E0200804"`` → 两项；空串/None → ``[]``。"""
    return [tip.strip() for tip in str(raw or "").split(",") if tip.strip()]


def has_chinese(raw: str) -> bool:
    """语言列表里有没有中文（``LanguageTag`` 以 ``zh`` 开头，大小写不敏感）。"""
    return any(tag.lower().startswith(CHINESE_PREFIX) for tag in parse_langs(raw))


def has_chinese_tips(raw: str) -> bool:
    """输入法 TIP 里有没有中文布局（含第三方输入法挂上来的 TIP）。"""
    for tip in parse_tips(raw):
        low = tip.lower()
        if any(code in low for code in CHINESE_LAYOUT_IDS):
            return True
        if low.startswith(CHINESE_PREFIX) or f"{CHINESE_PREFIX}-" in low:
            return True
    return False


def has_chinese_ime(langs: str, tips: str = "") -> bool:
    """两条口径合起来判：语言列表里有中文，**或者** TIP 里有中文布局。"""
    return has_chinese(langs) or has_chinese_tips(tips)


def _command(*, token: str, url: str, body: str, failure: str) -> str:
    """成功走 ``langs=``/``tips=`` 回传，抛异常就回一条 ``error=``（不让后台干等）。

    链接和令牌各只写一次：``$u`` / ``$h``，成功与失败两条路共用同一个 ``curl.exe``。
    """
    return (
        "$ErrorActionPreference='Stop';"
        f"$u='{url}';"
        f"$h='X-Vps-Report-Token: {token}';"
        f"try{{{body}}}catch{{$d='error={failure}'}};"
        "curl.exe -sS -o NUL -X POST -H $h -d $d $u"
    )


def check_command(*, token: str, url: str) -> str:
    """只读：查语言列表 + 输入法 TIP 并回传。**这条命令绝不改任何东西。**"""
    return _command(
        token=token,
        url=url,
        body=(
            "$w=Get-WinUserLanguageList;"
            f"$l={_LIST_LANGS};"
            f"$t={_LIST_TIPS};"
            "$d='langs='+$l+'&tips='+$t"
        ),
        failure="ime_check_failed",
    )


def remove_command(*, token: str, url: str) -> str:
    """写：把语言列表改成只有英文，再把改完之后的列表与 TIP 回传。

    注意：**调用方不采信这里的回报**，移除后会另外再敲一次 :func:`check_command` 复核。
    """
    return _command(
        token=token,
        url=url,
        body=(
            f"Set-WinUserLanguageList -LanguageList {ENGLISH_ONLY} -Force;"
            "$w=Get-WinUserLanguageList;"
            f"$l={_LIST_LANGS};"
            f"$t={_LIST_TIPS};"
            "$d='langs='+$l+'&tips='+$t+'&removed=1'"
        ),
        failure="ime_remove_failed",
    )
