"""构建编排（src/review/build.py）的单测。

全部用假 gp-packer，**不向对方发任何真实请求**。
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.gp_packer_errors import (
    GpPackerAuthError,
    GpPackerConflict,
    GpPackerError,
    GpPackerNotFound,
    GpPackerRateLimited,
)
from src.review.build import (
    BUILD_TIMEOUT_SECONDS,
    BuildCoordinator,
    BuildError,
)
from src.review.build_callback import (
    build_callback_url,
    hash_token,
    mint_callback_token,
    record_build_result,
    token_matches,
    validate_callback_base,
)
from src.store.review_build import ReviewBuildStore

BASE = "https://gplove.me"
LINK = {
    "url": "https://packer.invalid/u/PRJ-1/aab?sig=SIGNATURE",
    "filename": "PRJ-1-release(7).aab",
    "size": 63690932,
    "sha256": "CB6345ADCD752597654F626E07BFB60EF0C14EBAD43C6E31EA95B9ECA980C351",
}


class FakePacker:
    def __init__(self, *, create=None, build=None, builds=None, link=None):
        self._create = create
        self._build = build
        self._builds = builds or []
        self._link = link if link is not None else LINK
        self.create_calls: list[dict] = []
        self.get_build_calls: list[int] = []
        self.me_calls = 0
        self.me: dict | Exception = {"id": 1, "name": "t", "grants": ["files:*"]}

    async def get_me(self):
        self.me_calls += 1
        if isinstance(self.me, Exception):
            raise self.me
        return self.me

    async def create_build(self, appid, *, build_type="aab", callback_url=None):
        self.create_calls.append({"appid": appid, "build_type": build_type,
                                  "callback_url": callback_url})
        if isinstance(self._create, Exception):
            raise self._create
        return self._create or {"id": 12, "appid": appid, "status": "queued",
                                "build_type": "AAB", "version_code": 7}

    async def get_build(self, build_id, *, tail=0):
        self.get_build_calls.append(build_id)
        if isinstance(self._build, Exception):
            raise self._build
        return self._build or {"id": build_id, "appid": "PRJ-1", "status": "running"}

    async def list_builds(self):
        return self._builds

    async def get_public_link(self, appid, *, type_="aab"):
        if isinstance(self._link, Exception):
            raise self._link
        return self._link


@pytest.fixture
def store(tmp_path):
    s = ReviewBuildStore(tmp_path / "review.db")
    s.init_schema()
    return s


def _coordinator(store, packer, base=BASE):
    return BuildCoordinator(store=store, gp_packer=packer, callback_base_url=base)


# ---------- 令牌与回调地址 ----------


def test_mint_token_returns_plaintext_and_hash():
    token, digest = mint_callback_token()
    assert token and len(token) >= 32
    assert digest == hash_token(token)
    assert token_matches(digest, token) is True
    assert token_matches(digest, "wrong") is False
    assert token_matches("", token) is False


def test_callback_base_must_be_https_on_443():
    assert validate_callback_base("https://gplove.me/") == "https://gplove.me"
    assert validate_callback_base("https://gplove.me:443") == "https://gplove.me:443"
    for bad in ("http://gplove.me", "https://gplove.me:8443", "", "gplove.me"):
        with pytest.raises(ValueError):
            validate_callback_base(bad)


def test_callback_url_carries_token_in_query():
    url = build_callback_url(BASE, "task-1", "tok")
    assert url == "https://gplove.me/api/review/build-callback/task-1?token=tok"


# ---------- 发起 ----------


@pytest.mark.asyncio
async def test_ensure_build_enqueues_once_and_reuses_row(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)

    row = await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert row.build_id == 12
    assert row.status == "queued"
    assert row.version_code == 7
    # 明文令牌不落库。
    assert row.callback_token_hash != ""
    assert len(packer.create_calls) == 1
    assert packer.create_calls[0]["callback_url"].startswith(
        "https://gplove.me/api/review/build-callback/task-1?token="
    )

    again = await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert again.build_id == 12
    assert len(packer.create_calls) == 1  # 第二次不再发请求


@pytest.mark.asyncio
async def test_ensure_build_maps_403_to_actionable_error(store):
    packer = FakePacker(create=GpPackerAuthError("forbidden", status=403))
    coord = _coordinator(store, packer)
    with pytest.raises(BuildError) as exc:
        await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    message = str(exc.value)
    assert "HTTP 403" in message
    assert "授权" in message          # 仍然点明是授权/鉴权类问题
    assert "对方没给 detail" in message
    # 这份假 token 只有 files:*，报错里要如实写出来（而不是笼统说「可能没有 builds 授权」）。
    assert "files:*" in message


@pytest.mark.asyncio
async def test_ensure_build_403_reports_server_detail_and_token_grants(store):
    """403 时把对方原话和当前 token 的授权一起写出来（只读 /api/v1/me，不发构建）。"""
    packer = FakePacker(create=GpPackerAuthError(
        "forbidden", status=403, detail="builds not allowed for this appid"))
    packer.me = {"id": 6, "name": "gploveme", "grants": ["keys:*", "files:*", "builds:*"]}
    coord = _coordinator(store, packer)
    with pytest.raises(BuildError) as exc:
        await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    message = str(exc.value)
    assert "builds not allowed for this appid" in message
    assert "builds:*" in message
    assert packer.me_calls == 1
    assert len(packer.create_calls) == 1   # 只发了一次 POST，没重试


@pytest.mark.asyncio
async def test_ensure_build_rejects_non_https_callback_before_calling_packer(store):
    packer = FakePacker()
    coord = _coordinator(store, packer, base="http://gplove.me")
    with pytest.raises(BuildError):
        await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert packer.create_calls == []  # 根本没发请求


@pytest.mark.asyncio
async def test_conflict_adopts_running_build(store):
    packer = FakePacker(
        create=GpPackerConflict("build already running", status=409),
        builds=[
            {"id": 7, "appid": "OTHER", "status": "succeeded"},
            {"id": 99, "appid": "prj-1", "status": "running", "version_code": 8},
        ],
    )
    coord = _coordinator(store, packer)
    row = await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert row.build_id == 99
    assert row.adopted is True
    assert row.result_received is False
    assert len(packer.create_calls) == 1


@pytest.mark.asyncio
async def test_conflict_adopts_already_finished_build(store):
    packer = FakePacker(
        create=GpPackerConflict("build already running", status=409),
        builds=[{"id": 99, "appid": "PRJ-1", "status": "succeeded", "version_code": 8,
                 "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}]}],
    )
    coord = _coordinator(store, packer)
    row = await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert row.result_received is True
    assert row.status == "succeeded"


@pytest.mark.asyncio
async def test_conflict_without_matching_build_fails_loudly(store):
    packer = FakePacker(
        create=GpPackerConflict("build already running", status=409),
        builds=[{"id": 7, "appid": "OTHER", "status": "running"}],
    )
    coord = _coordinator(store, packer)
    with pytest.raises(BuildError):
        await coord.ensure_build(task_id="task-1", appid="PRJ-1")


# ---------- 等结果 ----------


@pytest.mark.asyncio
async def test_poll_returns_none_until_terminal(store):
    packer = FakePacker(build={"id": 12, "appid": "PRJ-1", "status": "running"})
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")

    assert await coord.poll_or_timeout("task-1") is None
    assert store.get("task-1").status == "running"


@pytest.mark.asyncio
async def test_poll_records_terminal_result(store):
    packer = FakePacker(build={
        "id": 12, "appid": "PRJ-1", "status": "succeeded", "version_code": 7,
        "error": None, "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}],
    })
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")

    row = await coord.poll_or_timeout("task-1")
    assert row is not None
    assert row.status == "succeeded"
    assert row.result_received is True
    assert row.version_code == 7
    # 终态之后再轮询不会重复打接口。
    assert await coord.poll_or_timeout("task-1") is not None
    assert packer.get_build_calls == [12]


@pytest.mark.asyncio
async def test_poll_swallows_rate_limit_and_network_error(store):
    packer = FakePacker(build=GpPackerRateLimited("rate limit exceeded", status=429))
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    assert await coord.poll_or_timeout("task-1") is None

    packer._build = GpPackerError("request failed: ConnectError")
    assert await coord.poll_or_timeout("task-1") is None
    assert store.get("task-1").result_received is False


@pytest.mark.asyncio
async def test_poll_raises_on_auth_error(store):
    packer = FakePacker(build=GpPackerAuthError("forbidden", status=403))
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    with pytest.raises(BuildError):
        await coord.poll_or_timeout("task-1")


@pytest.mark.asyncio
async def test_poll_times_out(store):
    packer = FakePacker(build={"id": 12, "appid": "PRJ-1", "status": "running"})
    coord = _coordinator(store, packer)
    row = await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    row.requested_at = datetime.now(timezone.utc) - timedelta(
        seconds=BUILD_TIMEOUT_SECONDS + 10
    )
    store.save(row)
    with pytest.raises(BuildError) as exc:
        await coord.poll_or_timeout("task-1")
    assert "分钟" in str(exc.value)
    assert packer.get_build_calls == []  # 超时后不再打接口


# ---------- 回调落库 ----------


@pytest.mark.asyncio
async def test_record_result_is_single_shot(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")

    payload = {"id": 12, "appid": "PRJ-1", "status": "succeeded", "version_code": 7,
               "error": None, "artifacts": [{"filename": LINK["filename"], "size": 1}]}
    first = record_build_result(store, "task-1", payload)
    assert first is not None
    # 重复回调 / 重放：不再落库。
    assert record_build_result(store, "task-1", payload) is None
    assert record_build_result(store, "task-1", {**payload, "status": "failed"}) is None


@pytest.mark.asyncio
async def test_record_result_rejects_mismatched_build(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    base = {"status": "succeeded", "version_code": 7}
    assert record_build_result(store, "task-1", {"id": 999, "appid": "PRJ-1", **base}) is None
    assert record_build_result(store, "task-1", {"id": 12, "appid": "OTHER", **base}) is None
    assert store.get("task-1").result_received is False


def test_record_result_unknown_task_returns_none(store):
    assert record_build_result(store, "nope", {"id": 1, "status": "succeeded"}) is None


# ---------- 取权威链接 ----------


@pytest.mark.asyncio
async def test_fetch_link_returns_authoritative_values(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    record_build_result(store, "task-1", {
        "id": 12, "appid": "PRJ-1", "status": "succeeded", "version_code": 7,
        "artifacts": [{"filename": LINK["filename"], "size": LINK["size"]}],
    })
    link = await coord.fetch_link(store.get("task-1"))
    assert link["url"] == LINK["url"]
    assert link["size"] == LINK["size"]
    assert link["sha256"] == LINK["sha256"]


@pytest.mark.asyncio
async def test_fetch_link_rejects_artifact_from_another_build(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    record_build_result(store, "task-1", {
        "id": 12, "appid": "PRJ-1", "status": "succeeded",
        "artifacts": [{"filename": "OTHER-release(9).aab", "size": 1}],
    })
    with pytest.raises(BuildError) as exc:
        await coord.fetch_link(store.get("task-1"))
    assert "不一致" in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_link_maps_404_and_403(store):
    packer = FakePacker(link=GpPackerNotFound("not found", status=404))
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    record_build_result(store, "task-1", {"id": 12, "appid": "PRJ-1", "status": "succeeded"})
    with pytest.raises(BuildError):
        await coord.fetch_link(store.get("task-1"))

    packer._link = GpPackerAuthError("forbidden", status=403)
    with pytest.raises(BuildError) as exc:
        await coord.fetch_link(store.get("task-1"))
    assert "files" in str(exc.value)


@pytest.mark.asyncio
async def test_fetch_link_refuses_when_build_not_succeeded(store):
    packer = FakePacker()
    coord = _coordinator(store, packer)
    await coord.ensure_build(task_id="task-1", appid="PRJ-1")
    record_build_result(store, "task-1", {"id": 12, "appid": "PRJ-1", "status": "failed",
                                          "error": "boom"})
    with pytest.raises(BuildError):
        await coord.fetch_link(store.get("task-1"))
