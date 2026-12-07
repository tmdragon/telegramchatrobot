import asyncio

import pytest

from src.review.vps_report import (
    KIND_CANARY,
    KIND_REPORT,
    ReportRegistry,
    TokenError,
    mint_token,
    verify_token,
)

SECRET = "s" * 32
TASK_ID = "task-1"


def test_mint_and_verify_roundtrip():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT)
    verify_token(SECRET, TASK_ID, KIND_REPORT, token)


def test_verify_rejects_other_task():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT)
    with pytest.raises(TokenError):
        verify_token(SECRET, "task-2", KIND_REPORT, token)


def test_verify_rejects_other_kind():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT)
    with pytest.raises(TokenError):
        verify_token(SECRET, TASK_ID, KIND_CANARY, token)


def test_verify_rejects_tampered_signature():
    issued, _, signature = mint_token(SECRET, TASK_ID, KIND_REPORT).partition(".")
    with pytest.raises(TokenError):
        verify_token(SECRET, TASK_ID, KIND_REPORT, f"{issued}.{signature[:-2]}xx")


def test_verify_rejects_other_secret():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT)
    with pytest.raises(TokenError):
        verify_token("another-secret", TASK_ID, KIND_REPORT, token)


def test_verify_rejects_expired():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT, now=1000)
    with pytest.raises(TokenError):
        verify_token(SECRET, TASK_ID, KIND_REPORT, token, now=1000 + 1801)


def test_verify_allows_within_ttl():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT, now=1000)
    verify_token(SECRET, TASK_ID, KIND_REPORT, token, now=1000 + 1800)


def test_verify_rejects_far_future_token():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT, now=1000)
    with pytest.raises(TokenError):
        verify_token(SECRET, TASK_ID, KIND_REPORT, token, now=0)


@pytest.mark.parametrize("bad", ["", "no-dot", "abc.def", "12.", ".sig", None, 123])
def test_verify_rejects_malformed(bad):
    with pytest.raises(TokenError):
        verify_token(SECRET, TASK_ID, KIND_REPORT, bad)


def test_verify_requires_secret():
    token = mint_token(SECRET, TASK_ID, KIND_REPORT)
    with pytest.raises(TokenError):
        verify_token("", TASK_ID, KIND_REPORT, token)


def test_mint_requires_secret():
    with pytest.raises(TokenError):
        mint_token("", TASK_ID, KIND_REPORT)


def test_mint_rejects_unknown_kind():
    with pytest.raises(TokenError):
        mint_token(SECRET, TASK_ID, "whatever")


def test_consume_is_single_use():
    registry = ReportRegistry()
    assert registry.consume("token-a") is True
    assert registry.consume("token-a") is False
    assert registry.consume("token-b") is True


def test_consumed_set_is_bounded():
    registry = ReportRegistry()
    for i in range(600):
        registry.consume(f"token-{i}")
    # 最早的一批被淘汰掉了，可以重新消费；最新的还在。
    assert registry.consume("token-0") is True
    assert registry.consume("token-599") is False


@pytest.mark.asyncio
async def test_deliver_then_wait():
    registry = ReportRegistry()
    registry.expect(TASK_ID, KIND_REPORT)
    registry.deliver(TASK_ID, KIND_REPORT, {"size": 1})
    assert await registry.wait(TASK_ID, KIND_REPORT, 1) == {"size": 1}


@pytest.mark.asyncio
async def test_wait_times_out():
    registry = ReportRegistry()
    registry.expect(TASK_ID, KIND_CANARY)
    assert await registry.wait(TASK_ID, KIND_CANARY, 0.05) is None


@pytest.mark.asyncio
async def test_deliver_before_expect_is_not_lost():
    registry = ReportRegistry()
    registry.deliver(TASK_ID, KIND_CANARY, {"ok": True})
    registry.expect(TASK_ID, KIND_CANARY)
    assert await registry.wait(TASK_ID, KIND_CANARY, 1) == {"ok": True}


@pytest.mark.asyncio
async def test_forget_clears_previous_round():
    registry = ReportRegistry()
    registry.expect(TASK_ID, KIND_CANARY)
    registry.deliver(TASK_ID, KIND_CANARY, {"ok": True})
    registry.forget(TASK_ID, KIND_CANARY)
    registry.expect(TASK_ID, KIND_CANARY)
    assert await registry.wait(TASK_ID, KIND_CANARY, 0.05) is None


@pytest.mark.asyncio
async def test_wait_without_expect_returns_none():
    registry = ReportRegistry()
    assert await registry.wait(TASK_ID, KIND_REPORT, 0.05) is None


def test_reset_clears_everything():
    registry = ReportRegistry()
    registry.consume("token-a")
    registry.deliver(TASK_ID, KIND_REPORT, {"size": 1})
    registry.reset()
    assert registry.consume("token-a") is True
    assert asyncio.run(registry.wait(TASK_ID, KIND_REPORT, 0.05)) is None
