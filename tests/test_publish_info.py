"""已上架后自动发送投放信息（src/bot/publish_info.py + broadcast 挂钩）测试。

覆盖：触发、发送、hash 拉取与回写、失败只报管理群、顺序（通报先发）。
全部用 fake 依赖：不发任何 Telegram 消息、不碰真实表格 / gp-packer。
"""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest

from src.bot.broadcast import BroadcastSvc
from src.bot.delivery_info import render_delivery_info
from src.bot.publish_info import AUTO_INFO_ENV, PublishInfoService
from src.models.project import Field, Mapping, Project, SheetView
from src.models.status import StatusCode, normalize
from src.web.cache import ProjectCache

pytestmark = pytest.mark.asyncio

ADMIN_GROUP = "-900"
CUSTOMER = "-100"


def _project(pid="TTR-6542", status="PUBLISHED", **overrides) -> Project:
    values = {
        "project_id": pid,
        "package_name": "com.lsrummyindia.rummyin",
        "class_name": "com.x.MainActivity",
        "sha1": "A1:83:FC:CE:B0:11",
        "sha256": "B5:96:58:56:34:46",
        "hash_value": "KRw6qO0AjWo+q1FLUz71yTHD1JI=",
        "privacy_policy": "https://example.com/p",
        "store_url": "https://play.google.com/store/apps/details?id=com.x",
    }
    values.update(overrides)
    fields = [
        Field(name=k, value=v, column_index=i + 1, row_index=7, recognized_as=k)
        for i, (k, v) in enumerate(values.items())
        if v is not None
    ]
    return Project(
        project_id=pid,
        project_name="Lucky rummy",
        package_name=values.get("package_name"),
        status=normalize(status),
        status_raw=status,
        status_changed_at=datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc),
        sheets=[SheetView(
            spreadsheet_id="ss1", sheet_name="工作表1",
            fields=fields, fetched_at=datetime.now(timezone.utc),
        )],
    )


def _bot():
    bot = MagicMock()
    bot.send_message = AsyncMock()
    bot.send_message_plain = AsyncMock()
    return bot


def _gp(appid="TTR-6542", info=None, resolve_exc=None, info_exc=None):
    gp = MagicMock()
    gp.resolve_canonical_appid = AsyncMock(
        side_effect=resolve_exc, return_value=appid,
    )
    gp.get_info = AsyncMock(
        side_effect=info_exc,
        return_value=info if info is not None else {
            # jks_sha256 故意一起给：验证不会被当成 hash 值用
            "jks_sha256": "8a5ecae91be581705d68b2a9376cc8f110d595918754aab495f4807bfb9c2bc8",
            "properties": "keyhash=KRw6qO0AjWo+q1FLUz71yTHD1JI=\nother=1\n",
        },
    )
    return gp


def _svc(bot=None, gp=None, sheet_repo=None, cache=None):
    return PublishInfoService(
        bot_service=bot or _bot(),
        gp_packer_client=gp,
        sheet_repo=sheet_repo,
        cache=cache,
        admin_broadcast_chats=[ADMIN_GROUP],
        admin_chat_id=42,
    )


def _sent_texts(bot) -> list[tuple[str, str]]:
    return [(c.args[0], c.args[1]) for c in bot.send_message_plain.await_args_list]


# ---------- 触发与发送 ----------

async def test_sends_delivery_info_to_broadcast_chats(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    p = _project()
    svc = _svc(bot=bot)
    result = await svc.after_published_broadcast(p, sent_chats=[CUSTOMER])
    assert result == {"sent": 1, "failed": 0}
    chats = _sent_texts(bot)
    assert [c for c, _ in chats] == [CUSTOMER]
    # 内容与手动 /info 完全一致（同一个渲染函数）
    assert chats[0][1] == render_delivery_info(p.project_id, {
        f.recognized_as: str(f.value) for sv in p.sheets for f in sv.fields
    })


async def test_disabled_by_default(monkeypatch):
    monkeypatch.delenv(AUTO_INFO_ENV, raising=False)
    bot = _bot()
    svc = _svc(bot=bot)
    result = await svc.after_published_broadcast(_project(), sent_chats=[CUSTOMER])
    assert result == {"skipped": "disabled"}
    bot.send_message_plain.assert_not_awaited()


async def test_no_broadcast_means_nothing_sent(monkeypatch):
    """通报没发成功（无群 / 发送失败）→ 不发投放信息，也不报管理群。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    svc = _svc(bot=bot)
    result = await svc.after_published_broadcast(_project(), sent_chats=[])
    assert result == {"skipped": "no_broadcast"}
    bot.send_message_plain.assert_not_awaited()


async def test_non_published_project_skipped(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    svc = _svc(bot=bot)
    result = await svc.after_published_broadcast(
        _project(status="SECOND_REVIEW"), sent_chats=[CUSTOMER],
    )
    assert result == {"skipped": "not_published"}
    bot.send_message_plain.assert_not_awaited()


async def test_multi_chat_dedup(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    svc = _svc(bot=bot)
    await svc.after_published_broadcast(
        _project(), sent_chats=[CUSTOMER, CUSTOMER, "-101"],
    )
    assert [c for c, _ in _sent_texts(bot)] == [CUSTOMER, "-101"]


async def test_same_project_handled_once(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    svc = _svc(bot=bot)
    p = _project()
    await svc.after_published_broadcast(p, sent_chats=[CUSTOMER])
    second = await svc.after_published_broadcast(p, sent_chats=[CUSTOMER])
    assert second == {"skipped": "already_handled"}
    assert len(_sent_texts(bot)) == 1


# ---------- hash 拉取 + 回写 ----------

async def test_missing_hash_fetched_from_keyhash_and_written_back(monkeypatch):
    """hash 值缺失 → 取 properties.keyhash（不是 jks_sha256）→ 只写 hash值 一列 → 发客户群。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    gp = _gp()  # 默认 info 同时带 jks_sha256 和 properties.keyhash
    sheet_repo = MagicMock()
    sheet_repo.update_cell = MagicMock(return_value="KRw6qO0AjWo+q1FLUz71yTHD1JI=")
    cache = ProjectCache()
    p = _project(hash_value="")
    cache.replace([p])
    svc = _svc(bot=bot, gp=gp, sheet_repo=sheet_repo, cache=cache)

    result = await svc.after_published_broadcast(p, sent_chats=[CUSTOMER])

    assert result == {"sent": 1, "failed": 0}
    gp.resolve_canonical_appid.assert_awaited_once_with("TTR-6542")
    gp.get_info.assert_awaited_once_with("TTR-6542")
    # 只写「hash值」这一列，写的是 keyhash
    sheet_repo.update_cell.assert_called_once()
    args = sheet_repo.update_cell.call_args.args
    assert args == ("ss1", "工作表1", 7, 6, "KRw6qO0AjWo+q1FLUz71yTHD1JI=")
    # 客户群拿到的就是自动补齐后的值；jks_sha256 不出现在任何地方
    sent_text = _sent_texts(bot)[0][1]
    assert "KRw6qO0AjWo+q1FLUz71yTHD1JI=" in sent_text
    assert "8a5ecae91be581705d68b2a9376cc8f110d595918754aab495f4807bfb9c2bc8" not in sent_text
    # cache 里的字段也同步了（之后手动 /info 直接可用）
    field = next(
        f for sv in p.sheets for f in sv.fields if f.recognized_as == "hash_value"
    )
    assert field.value == "KRw6qO0AjWo+q1FLUz71yTHD1JI="


async def test_keyhash_written_verbatim_and_hashkey_fallback(monkeypatch):
    """值原样写入（只裁剪首尾空白，不改大小写/格式）；旧字段名 hashKey 兜底。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    gp = _gp(info={"properties": "hashKey=  EDmVXbobauHOPV/4MYtxeLVtp/g=  \n"})
    sheet_repo = MagicMock()
    sheet_repo.update_cell = MagicMock(return_value="EDmVXbobauHOPV/4MYtxeLVtp/g=")
    svc = _svc(bot=bot, gp=gp, sheet_repo=sheet_repo)

    result = await svc.after_published_broadcast(
        _project(hash_value=""), sent_chats=[CUSTOMER],
    )

    assert result == {"sent": 1, "failed": 0}
    assert sheet_repo.update_cell.call_args.args[4] == "EDmVXbobauHOPV/4MYtxeLVtp/g="


async def test_existing_hash_is_not_rewritten(monkeypatch):
    """表格里已经有 hash 值 → 不拉 gp-packer、不写表，直接发。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    gp = _gp()
    sheet_repo = MagicMock()
    svc = _svc(bot=bot, gp=gp, sheet_repo=sheet_repo)

    result = await svc.after_published_broadcast(_project(), sent_chats=[CUSTOMER])

    assert result == {"sent": 1, "failed": 0}
    gp.resolve_canonical_appid.assert_not_awaited()
    gp.get_info.assert_not_awaited()
    sheet_repo.update_cell.assert_not_called()
    assert "KRw6qO0AjWo+q1FLUz71yTHD1JI=" in _sent_texts(bot)[0][1]


@pytest.mark.parametrize("case", [
    "no_client", "resolve_error", "not_on_server", "info_error",
    "no_properties", "no_keyhash", "empty_keyhash",
])
async def test_hash_fetch_failure_only_alerts_admin(monkeypatch, case):
    """拉 hash 失败（含 keyhash 缺失/为空）→ 只报管理群，不写表、不发客户群。

    info 里带了 jks_sha256 也不兜底（用户 2026-12-11 拍板）。
    """
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    gp = None
    if case == "resolve_error":
        gp = _gp(resolve_exc=RuntimeError("timeout"))
    elif case == "not_on_server":
        gp = _gp(appid=None)
    elif case == "info_error":
        gp = _gp(info_exc=RuntimeError("429 rate limited"))
    elif case == "no_properties":
        gp = _gp(info={"jks_sha256": "8a5ecae91be5"})
    elif case == "no_keyhash":
        gp = _gp(info={"jks_sha256": "8a5ecae91be5", "properties": "other=1\n"})
    elif case == "empty_keyhash":
        gp = _gp(info={"jks_sha256": "8a5ecae91be5", "properties": "keyhash=\n"})
    sheet_repo = MagicMock()
    svc = _svc(bot=bot, gp=gp, sheet_repo=sheet_repo)

    result = await svc.after_published_broadcast(
        _project(hash_value=""), sent_chats=[CUSTOMER],
    )

    assert result["skipped"] == "hash_fetch_failed"
    sheet_repo.update_cell.assert_not_called()  # 没拉到就不写表
    chats = _sent_texts(bot)
    assert [c for c, _ in chats] == [ADMIN_GROUP]  # 客户群一条都没有
    text = chats[0][1]
    assert "TTR-6542" in text and "hash值" in text and "原因" in text


async def test_write_back_failure_still_sends_and_alerts(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    gp = _gp(info={"properties": "keyhash=deadbeef\n"})
    sheet_repo = MagicMock()
    sheet_repo.update_cell = MagicMock(side_effect=RuntimeError("gspread 502"))
    svc = _svc(bot=bot, gp=gp, sheet_repo=sheet_repo)

    result = await svc.after_published_broadcast(
        _project(hash_value=""), sent_chats=[CUSTOMER],
    )

    assert result == {"sent": 1, "failed": 0}
    chats = dict(_sent_texts(bot))
    assert "deadbeef" in chats[CUSTOMER]
    assert "回写表格失败" in chats[ADMIN_GROUP]


# ---------- 其它字段缺失 ----------

async def test_other_field_missing_only_alerts_admin(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    bot = _bot()
    svc = _svc(bot=bot, gp=_gp())
    result = await svc.after_published_broadcast(
        _project(class_name=None), sent_chats=[CUSTOMER],
    )
    assert result["skipped"] == "missing_fields"
    chats = _sent_texts(bot)
    assert [c for c, _ in chats] == [ADMIN_GROUP]
    assert "类名" in chats[0][1] and "TTR-6542" in chats[0][1]


# ---------- broadcast 挂钩（顺序 / 触发条件） ----------

def _broadcast_deps(mappings, prior=None, send_side_effect=None):
    bot = _bot()
    bot.send_message = AsyncMock(side_effect=send_side_effect)
    mapping_repo = MagicMock()
    mapping_repo.load_all = MagicMock(return_value=mappings)
    store = MagicMock()
    store.log_broadcast = MagicMock()
    store.record_status = MagicMock()
    store.save_mapping_snapshot = MagicMock()
    store.latest_successful_broadcast = MagicMock(return_value=prior)
    return bot, mapping_repo, store


async def test_hook_fires_after_published_broadcast(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project()
    bot, mapping_repo, store = _broadcast_deps([Mapping(project_id=p.project_id, chat_id=CUSTOMER)])
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    info_svc = _svc(bot=bot)
    svc.publish_info_svc = info_svc

    result = await svc.broadcast_project(p)

    assert result["sent"] == 1
    assert result["sent_chats"] == [CUSTOMER]
    # 通报先发、投放信息后发（同一 bot 的调用顺序）
    assert bot.send_message.await_count == 1
    assert [c for c, _ in _sent_texts(bot)] == [CUSTOMER]


async def test_hook_not_fired_when_broadcast_fails(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project()
    bot, mapping_repo, store = _broadcast_deps(
        [Mapping(project_id=p.project_id, chat_id=CUSTOMER)],
        send_side_effect=RuntimeError("telegram down"),
    )
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    svc.publish_info_svc = _svc(bot=bot)

    result = await svc.broadcast_project(p)

    assert result["failed"] == 1
    assert result["sent_chats"] == []
    bot.send_message_plain.assert_not_awaited()  # 客户群/管理群都没有投放信息


async def test_hook_not_fired_without_targets(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project()
    bot, mapping_repo, store = _broadcast_deps([])
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    svc.publish_info_svc = _svc(bot=bot)

    await svc.broadcast_project(p)

    bot.send_message_plain.assert_not_awaited()


async def test_hook_not_fired_when_already_published_before(monkeypatch):
    """重复播报（重试 / 重启后首刷）不是「状态变成已上架」→ 不发。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project()
    bot, mapping_repo, store = _broadcast_deps(
        [Mapping(project_id=p.project_id, chat_id=CUSTOMER)],
        prior=("PUBLISHED", "2026-12-10T10:00:00+00:00", "old card"),
    )
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    svc.publish_info_svc = _svc(bot=bot)

    await svc.broadcast_project(p)

    bot.send_message_plain.assert_not_awaited()


async def test_multi_mapping_fanout_and_dedup(monkeypatch):
    """一个项目多个客户群 → 通报与投放信息都多群全发、chat_id 去重。"""
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project()
    mappings = [
        Mapping(project_id=p.project_id, chat_id=CUSTOMER),
        Mapping(project_id=p.project_id, chat_id="-101"),
        Mapping(project_id=p.project_id, chat_id=CUSTOMER),  # 重复群
    ]
    bot, mapping_repo, store = _broadcast_deps(mappings)
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    svc.publish_info_svc = _svc(bot=bot)

    result = await svc.broadcast_project(p)

    assert result["sent"] == 2
    assert sorted(result["sent_chats"]) == sorted([CUSTOMER, "-101"])
    assert sorted(c for c, _ in _sent_texts(bot)) == sorted([CUSTOMER, "-101"])


async def test_non_published_broadcast_does_not_send_info(monkeypatch):
    monkeypatch.setenv(AUTO_INFO_ENV, "1")
    p = _project(status="SECOND_REVIEW")
    bot, mapping_repo, store = _broadcast_deps([Mapping(project_id=p.project_id, chat_id=CUSTOMER)])
    svc = BroadcastSvc(bot, mapping_repo, store, ProjectCache(), 42, retry_delays=(0, 0, 0))
    svc.publish_info_svc = _svc(bot=bot)

    await svc.broadcast_project(p)

    bot.send_message_plain.assert_not_awaited()
