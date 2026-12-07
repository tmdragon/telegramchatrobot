"""项目表 `vps_info` 列的解析（src/web/vps_info.py）。

样例值一律用占位符：这一列装的是真实凭据，测试文件里不能出现真链接、真密码。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from src.web.vps_info import VpsInfoError, is_expired, parse_vps_info

BEIJING = timezone(timedelta(hours=8))
UTC = timezone.utc

# 结构照真实单元格，值全部替换。
SAMPLE = (
    "https://home.kuniaovps.com/i/remote/32?type=share&key=FAKEKEY0000&ipAddress=203.0.113.7 "
    "访问密码：FAKEPW 企业名称：手机尾号0000的公司1 服务器名称：转让-越南-住宅-00000 "
    "链接有效期至：2026-12-11 10:50:30"
)


# ---------- 正常解析 ----------

def test_parses_the_real_world_shape():
    access = parse_vps_info(SAMPLE)

    assert access.url == (
        "https://home.kuniaovps.com/i/remote/32?type=share&key=FAKEKEY0000&ipAddress=203.0.113.7"
    )
    assert access.password == "FAKEPW"
    assert access.enterprise == "手机尾号0000的公司1"
    assert access.server_name == "转让-越南-住宅-00000"
    assert access.expires_at == datetime(2026, 12, 11, 10, 50, 30, tzinfo=BEIJING)


def test_expiry_time_colons_are_not_mistaken_for_labels():
    """`10:50:30` 里的冒号不能把时间拆成假标签。"""
    access = parse_vps_info(SAMPLE)

    assert access.server_name == "转让-越南-住宅-00000"
    assert access.expires_at == datetime(2026, 12, 11, 10, 50, 30, tzinfo=BEIJING)


def test_expiry_is_read_as_beijing_time():
    """单元格不带时区，但已确认是北京时间：解析结果必须带 +08:00，不看进程时区。"""
    access = parse_vps_info(SAMPLE)

    assert access.expires_at.utcoffset() == timedelta(hours=8)
    assert access.expires_at.astimezone(UTC) == datetime(2026, 12, 11, 2, 50, 30, tzinfo=UTC)


def test_accepts_half_width_colon():
    access = parse_vps_info(
        "https://example.invalid/s 访问密码:FAKEPW 链接有效期至:2026-12-11 10:50:30"
    )

    assert access.password == "FAKEPW"
    assert access.expires_at == datetime(2026, 12, 11, 10, 50, 30, tzinfo=BEIJING)


def test_accepts_short_password_alias():
    access = parse_vps_info("https://example.invalid/s 密码：FAKEPW")

    assert access.password == "FAKEPW"


def test_accepts_short_expiry_alias():
    access = parse_vps_info("https://example.invalid/s 访问密码：FAKEPW 有效期至：2026-12-11 10:50")

    assert access.expires_at == datetime(2026, 12, 11, 10, 50, tzinfo=BEIJING)


def test_values_may_contain_spaces():
    access = parse_vps_info(
        "https://example.invalid/s 访问密码：FAKEPW 企业名称：某某 科技 有限公司"
    )

    assert access.enterprise == "某某 科技 有限公司"


def test_optional_fields_are_none_when_absent():
    access = parse_vps_info("https://example.invalid/s 访问密码：FAKEPW")

    assert access.enterprise is None
    assert access.server_name is None
    assert access.expires_at is None


def test_unparsable_expiry_does_not_fail_the_parse():
    access = parse_vps_info("https://example.invalid/s 访问密码：FAKEPW 链接有效期至：待定")

    assert access.password == "FAKEPW"
    assert access.expires_at is None


# ---------- 不可用的单元格 ----------

@pytest.mark.parametrize("value", ["", "   ", None, 123, [], {}])
def test_rejects_empty_or_non_string(value):
    with pytest.raises(VpsInfoError):
        parse_vps_info(value)


def test_requires_a_share_link():
    with pytest.raises(VpsInfoError) as exc:
        parse_vps_info("访问密码：FAKEPW 服务器名称：某某")

    assert "分享链接" in str(exc.value)


def test_requires_a_password():
    with pytest.raises(VpsInfoError) as exc:
        parse_vps_info("https://example.invalid/s 企业名称：某某")

    assert "访问密码" in str(exc.value)


def test_error_message_never_echoes_the_cell():
    """异常信息要能直接进日志，所以不能带链接、key 或密码。"""
    with pytest.raises(VpsInfoError) as exc:
        parse_vps_info("https://example.invalid/s?key=FAKEKEY0000 企业名称：某某")

    message = str(exc.value)
    assert "FAKEKEY0000" not in message
    assert "example.invalid" not in message


# ---------- 过期判定 ----------

def test_is_expired_false_before_expiry():
    access = parse_vps_info(SAMPLE)

    assert is_expired(access, now=datetime(2026, 12, 11, 10, 49, 59)) is False


def test_is_expired_true_at_expiry():
    access = parse_vps_info(SAMPLE)

    assert is_expired(access, now=datetime(2026, 12, 11, 10, 50, 30)) is True


def test_is_expired_compares_absolute_instants_not_the_server_clock():
    """服务跑在 UTC 上也不能算错：北京时间 10:50:30 就是 UTC 02:50:30。

    若按"朴素本地时间"比，UTC 服务器会在真正过期后还把链接当成有效 8 小时。
    """
    access = parse_vps_info(SAMPLE)

    assert is_expired(access, now=datetime(2026, 12, 11, 2, 50, 29, tzinfo=UTC)) is False
    assert is_expired(access, now=datetime(2026, 12, 11, 2, 50, 30, tzinfo=UTC)) is True


def test_is_expired_none_when_expiry_unknown():
    """不知道就返回 None，不能悄悄当成"没过期"。"""
    access = parse_vps_info("https://example.invalid/s 访问密码：FAKEPW")

    assert is_expired(access) is None


def test_is_expired_defaults_to_now():
    access = parse_vps_info("https://example.invalid/s 访问密码：FAKEPW 链接有效期至：2000-01-01 00:00:00")

    assert is_expired(access) is True
