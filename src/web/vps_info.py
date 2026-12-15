"""项目表 `vps_info` 列的解析。

单元格形态（真实样例，值已替换成占位符）：

    https://home.kuniaovps.com/i/remote/<id>?type=share&key=<key>&ipAddress=<ip>
    访问密码：<密码> 企业名称：<企业> 服务器名称：<服务器> 链接有效期至：2026-12-11 10:50:30

要点：

- **返回值是敏感数据**：里面带分享链接的 `key` 和访问密码，拿到即可直接进远程桌面。
  所以解析结果不进日志、不进审计、不写文件，异常信息里也绝不回显原值。
- 只按**已知标签**切分，不按冒号切：过期时间 `10:50:30` 里就有冒号，按冒号切会把
  时间拆成假标签。代价是**未知标签会被并进前一个值**（例如后面多写一个「备注：xxx」，
  它会变成密码的一部分），所以表格里新增字段时要同步加进 `_LABELS`。
- `链接有效期至` 是**北京时间**（服务商页面按北京时间展示，单元格里不带时区，已确认）。
  解析时显式挂上 +08:00，**不依赖进程所在时区**：服务跑在 UTC 上时，若按"朴素本地时间"
  比较，链接会在真正过期后还被当成有效 8 小时。中国没有夏令时，固定偏移就是准确值。
- 过期时间解析不出来不算错：返回 `expires_at=None`，由调用方决定是拦住还是放行。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from src.web.filters import humanize_duration

# 单元格里写的有效期是北京时间；固定偏移即可，不引入 zoneinfo（Windows 上缺 tzdata）。
_BEIJING = timezone(timedelta(hours=8))

# 分享链接的寿命以天计（样例里给了约 4 天），剩不到一天就提醒去表格里换一条。
ACCESS_WARNING_SECONDS = 24 * 3600

# 字段 → 单元格里可能出现的标签写法（长写法排前面，`有效期至` 是 `链接有效期至` 的后缀）。
_LABELS: dict[str, tuple[str, ...]] = {
    "password": ("访问密码", "密码"),
    "enterprise": ("企业名称",),
    "server_name": ("服务器名称",),
    "expires_at": ("链接有效期至", "有效期至"),
}

_ALL_LABELS = sorted(
    {alias for aliases in _LABELS.values() for alias in aliases},
    key=len,
    reverse=True,
)
# 捕获组让 re.split 返回 [前缀, 标签1, 值1, 标签2, 值2, ...]。
_LABEL_RE = re.compile("(" + "|".join(map(re.escape, _ALL_LABELS)) + r")\s*[：:]\s*")
_URL_RE = re.compile(r"https?://\S+")

_EXPIRES_FORMATS = ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S")


class VpsInfoError(ValueError):
    """`vps_info` 单元格不可用。信息里只说缺了什么，不回显单元格内容。"""


@dataclass(frozen=True)
class VpsAccess:
    """一条远程桌面访问凭据。**整个对象都不能进日志、审计或接口响应。**"""

    url: str
    password: str
    enterprise: Optional[str] = None
    server_name: Optional[str] = None
    expires_at: Optional[datetime] = None  # 带 +08:00 的时间；None = 单元格里没写或认不出


def _parse_expires(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    for fmt in _EXPIRES_FORMATS:
        try:
            return datetime.strptime(raw.strip(), fmt).replace(tzinfo=_BEIJING)
        except ValueError:
            continue
    return None


def parse_vps_info(value: Any) -> VpsAccess:
    """把 `vps_info` 单元格解析成 :class:`VpsAccess`。

    只在两样必需的东西缺失时抛 :class:`VpsInfoError`：分享链接、访问密码。
    企业名称 / 服务器名称 / 过期时间都是可选的。
    """
    if not isinstance(value, str) or not value.strip():
        raise VpsInfoError("vps_info 为空")

    url_match = _URL_RE.search(value)
    if url_match is None:
        raise VpsInfoError("vps_info 里没有找到分享链接")

    parts = _LABEL_RE.split(value)
    fields: dict[str, str] = {}
    # parts[0] 是第一个标签之前的内容（通常就是链接），之后成对出现：标签、值。
    for i in range(1, len(parts) - 1, 2):
        label, raw_value = parts[i], parts[i + 1].strip()
        for key, aliases in _LABELS.items():
            if label in aliases:
                fields[key] = raw_value
                break

    password = fields.get("password", "")
    if not password:
        raise VpsInfoError("vps_info 里没有访问密码")

    return VpsAccess(
        url=url_match.group(0),
        password=password,
        enterprise=fields.get("enterprise") or None,
        server_name=fields.get("server_name") or None,
        expires_at=_parse_expires(fields.get("expires_at")),
    )


def is_expired(access: VpsAccess, now: Optional[datetime] = None) -> Optional[bool]:
    """分享链接是否已过期。

    返回 ``None`` 表示**不知道**：单元格里没写有效期，或者写的时间认不出来。
    调用方要自己决定这种情况是拦住还是放行——不能当成"没过期"直接跑。

    比较的是**绝对时刻**，与进程时区无关：``now`` 缺省取当前 UTC；带时区的 ``now`` 原样使用；
    朴素 ``now`` 按北京时间理解（和单元格同一套写法）。
    """
    if access.expires_at is None:
        return None
    if now is None:
        now = datetime.now(timezone.utc)
    elif now.tzinfo is None:
        now = now.replace(tzinfo=_BEIJING)
    return now >= access.expires_at


def _badge(state: str, text: str, title: str = "", seconds_left: Optional[int] = None) -> dict:
    return {"state": state, "text": text, "title": title, "seconds_left": seconds_left}


def describe_access(value: Any, now: Optional[datetime] = None) -> dict:
    """单元格 → 徽章信息 ``{state, text, title, seconds_left}``。

    徽章会进 DOM，所以这里**只回状态和文案**：链接、`key`、访问密码、企业名称、服务器名称
    一个都不回，连具体到期时刻也不回（`title` 留空），只给"还剩多久 / 已过期多久"。

    state:
      - ``unknown`` 单元格为空（text 为空，模板不渲染徽章）或没写有效期（text="有效期未知"）
      - ``invalid`` 单元格不完整（缺分享链接或访问密码），提示去表格里补
      - ``expired`` 分享链接已过期
      - ``soon``    剩余不足 :data:`ACCESS_WARNING_SECONDS`
      - ``ok``      剩余时间充足

    ``unknown`` **不等于**"还能用"：没写有效期时模板会明确显示"有效期未知"，
    不让调用方把它当成未过期。
    """
    if not isinstance(value, str) or not value.strip():
        return _badge("unknown", "")

    try:
        access = parse_vps_info(value)
    except VpsInfoError as exc:
        # 异常信息只说缺了什么，不含单元格内容（见 VpsInfoError）。
        return _badge("invalid", "vps_info 不完整", str(exc))

    if access.expires_at is None:
        return _badge("unknown", "有效期未知")

    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=_BEIJING)
    seconds_left = int((access.expires_at - reference).total_seconds())

    if seconds_left <= 0:
        return _badge("expired", f"链接已过期 {humanize_duration(-seconds_left)}", "", seconds_left)
    if seconds_left <= ACCESS_WARNING_SECONDS:
        return _badge("soon", f"即将过期 · 剩 {humanize_duration(seconds_left)}", "", seconds_left)
    return _badge("ok", f"有效期剩 {humanize_duration(seconds_left)}", "", seconds_left)

def access_password_problem(raw: Any) -> str | None:
    """访问密码字段能不能直接用；能用返回 ``None``，不能用返回**一句不含明文的原因**。

    2026-12-13 的 VPS-009 就是反例：机器表里的访问密码是 ``<6位密码>链接状态：生效中``——
    粘贴分享内容时把面板上的状态文字一起带进来了。worker 把它整段当密码敲进面板，
    面板不放行，任务白等两分钟才以「没等到远程桌面」失败。

    这里**不做猜测性清洗**（自动截前几位有可能截出另一个错密码），只判定并给出可执行的提示。
    """
    if not isinstance(raw, str) or not raw.strip():
        return "是空的"
    text = raw.strip()
    if not text.isascii():
        return "里面混进了中文等非 ASCII 文字（多半是把面板上的状态说明一起粘进来了）"
    if any(ch.isspace() for ch in text):
        return "里面混进了空格分隔的多余文字（只该填密码本身）"
    return None
