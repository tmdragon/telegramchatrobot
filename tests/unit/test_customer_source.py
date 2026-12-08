"""客户来源规则与阈值（纯展示，不拦绑定）。"""
from src.web.customer_source import (
    DANGER_AT,
    LEVEL_DANGER,
    LEVEL_OK,
    LEVEL_WARN,
    NO_PREFIX,
    WARN_AT,
    distribution,
    level_of,
    source_of,
)


# ---------- 来源 = 编号第一个「-」之前的部分 ----------

def test_source_is_prefix_before_first_dash():
    assert source_of("MD-0853") == "MD"
    assert source_of("DUND-0002(0001B)-H") == "DUND"
    assert source_of("K1-0001") == "K1"


def test_source_ignores_case_and_whitespace():
    assert source_of("md-0853") == "MD"
    assert source_of("  Md-0853  ") == "MD"


def test_no_dash_or_empty_prefix_counts_as_no_prefix():
    assert source_of("NOPREFIX") == NO_PREFIX
    assert source_of("-0853") == NO_PREFIX
    assert source_of("") == NO_PREFIX
    assert source_of(None) == NO_PREFIX


# ---------- 阈值：≤2 绿、3~5 黄、>5 红 ----------

def test_level_thresholds():
    assert (WARN_AT, DANGER_AT) == (3, 6)
    assert [level_of(n) for n in (0, 1, 2)] == [LEVEL_OK] * 3
    assert [level_of(n) for n in (3, 4, 5)] == [LEVEL_WARN] * 3
    assert [level_of(n) for n in (6, 7, 20)] == [LEVEL_DANGER] * 3


# ---------- 分布 ----------

def test_distribution_counts_sorts_and_marks_top():
    dist = distribution(["MD-1", "md-2", "K1-1", "DUND-0002(0001B)-H", "NOPREFIX"])
    assert [(d["source"], d["count"]) for d in dist] == [
        ("MD", 2), ("DUND", 1), ("K1", 1), (NO_PREFIX, 1),
    ]
    assert [d["top"] for d in dist] == [True, False, False, False]
    assert dist[0]["level"] == LEVEL_OK


def test_distribution_levels_follow_counts():
    ids = [f"MD-{i}" for i in range(6)] + ["K1-1", "K1-2", "K1-3"]
    dist = {d["source"]: d for d in distribution(ids)}
    assert (dist["MD"]["count"], dist["MD"]["level"]) == (6, LEVEL_DANGER)
    assert dist["MD"]["level_text"]
    assert (dist["K1"]["count"], dist["K1"]["level"]) == (3, LEVEL_WARN)
    assert dist["K1"]["level_text"]


def test_distribution_dedupes_and_handles_empty():
    assert distribution(["MD-1", "MD-1"]) == [
        {"source": "MD", "count": 1, "level": LEVEL_OK, "level_text": "", "top": True}
    ]
    assert distribution([]) == []
    assert distribution(None) == []
