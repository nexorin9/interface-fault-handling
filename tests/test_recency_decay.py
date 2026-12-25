"""任务 58：近期优先与时序衰减加权测试。

断言组对齐 task.json id 58 的 steps：同一相关度下新事实排在旧事实前、
地板值生效、时间窗过滤生效；另加半衰期、边界、叠加生效、展示时间不改动、
参数登记。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, List

import pytest

from ifh.adapters.file_drop import FileDropAdapter
from ifh.engine.cluster import THRESHOLD_REGISTRY
from ifh.engine.recency import (
    RECENCY_FLOOR,
    RECENCY_HALF_LIFE_DAYS,
    apply_recency_ranking,
    recency_weight,
    recent_days_filter,
)
from ifh.engine.retrieve import search_fused
from ifh.models import FaultFact

_CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 25, 12, 0, 0, tzinfo=_CST)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"


def _fact(fact_id: str, event_time: str, **overrides: Any) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time=event_time,
        ingest_time=event_time,
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="数据库连接超时",
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop.csv",
        source_line=2,
        batch_date=event_time[:10],
        source_kind="file_drop",
        summary="数据库连接超时",
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


# ---------------------------------------------------------------- 衰减权重


def test_newer_ranks_above_older_at_same_relevance():
    """同一相关度下新事实排在旧事实前：上周的分高、三个月的分低。"""
    fresh = recency_weight((NOW - timedelta(days=7)).isoformat(), now=NOW)   # 恰 7 天前
    stale = recency_weight((NOW - timedelta(days=91)).isoformat(), now=NOW)  # 3 个月前
    assert fresh > stale
    assert fresh == pytest.approx(RECENCY_FLOOR + (1 - RECENCY_FLOOR) * 0.5 ** (7 / 30), rel=1e-6)


def test_floor_value_takes_effect():
    """地板值生效：很旧的事实权重不低于地板，不清零。"""
    ancient = recency_weight("2024-01-01T00:00:00+08:00", now=NOW)  # 近两年
    assert ancient >= RECENCY_FLOOR
    assert ancient == pytest.approx(RECENCY_FLOOR, abs=0.01)
    # 任意年龄都 ≥ 地板
    for days in (60, 180, 365, 1000):
        moment = NOW - timedelta(days=days)
        assert recency_weight(moment.isoformat(), now=NOW) >= RECENCY_FLOOR


def test_half_life_boundary():
    """半衰期边界：年龄恰为半衰期 → 权重 = floor + (1-floor)×0.5。"""
    half = recency_weight((NOW - timedelta(days=RECENCY_HALF_LIFE_DAYS)).isoformat(), now=NOW)
    assert half == pytest.approx(RECENCY_FLOOR + (1 - RECENCY_FLOOR) * 0.5, rel=1e-6)


def test_edge_behaviors_written_down():
    """边界写死：未来事件 1.0；时间缺失/非法按地板值保守计；权重单调不增。"""
    future = recency_weight((NOW + timedelta(days=3)).isoformat(), now=NOW)
    assert future == 1.0
    assert recency_weight("", now=NOW) == RECENCY_FLOOR
    assert recency_weight("not-a-time", now=NOW) == RECENCY_FLOOR
    assert recency_weight(None, now=NOW) == RECENCY_FLOOR

    # 单调不增
    weights = [recency_weight((NOW - timedelta(days=d)).isoformat(), now=NOW)
               for d in range(0, 200, 10)]
    assert weights == sorted(weights, reverse=True)


def test_custom_params_injectable():
    """半衰期与地板值可调（配置注入），缺省走模块常量。"""
    weight = recency_weight((NOW - timedelta(days=10)).isoformat(), now=NOW,
                            half_life_days=10.0, floor=0.5)
    # 年龄=半衰期 → 0.5 + 0.5×0.5 = 0.75
    assert weight == pytest.approx(0.75)


# ---------------------------------------------------------------- 显式过滤与叠加


def test_recent_days_filter():
    """显式「只看最近 N 天」过滤：窗内保留（含边界）、窗外剔除、缺时间不进。"""
    facts = [
        _fact("in-1", "2026-12-20T08:00:00+08:00"),
        _fact("boundary", "2026-12-18T12:00:00+08:00"),   # 恰 7 天边界
        _fact("out", "2026-12-10T08:00:00+08:00"),
        _fact("no-time", ""),
    ]
    result = recent_days_filter([f.to_dict() for f in facts], 7, now=NOW)
    ids = {f["fact_id"] for f in result}
    assert "in-1" in ids
    assert "boundary" in ids, "恰在边界（= cutoff）含等号保留"
    assert "out" not in ids
    assert "no-time" not in ids, "时间缺失不进「最近 N 天」"

    with pytest.raises(ValueError):
        recent_days_filter(facts, 0, now=NOW)


def test_filter_and_decay_stack():
    """时间窗过滤与衰减加权叠加生效：先过滤后加权。"""
    from types import SimpleNamespace

    facts = [
        _fact("old-in-window", "2026-12-19T08:00:00+08:00"),  # 6 天前，窗内但较旧
        _fact("fresh", "2026-12-25T08:00:00+08:00"),          # 今天
    ]
    filtered = recent_days_filter([f.to_dict() for f in facts], 7, now=NOW)
    assert len(filtered) == 2

    # apply_recency_ranking 消费对象口径（FusedHit 同款：.fact.event_time / .score）
    hits = [
        SimpleNamespace(fact=SimpleNamespace(event_time=row["event_time"]), score=0.8)
        for row in filtered
    ]
    ranked = apply_recency_ranking(hits, now=NOW)
    assert ranked[0]["recency_weight"] >= ranked[1]["recency_weight"]
    assert ranked[0]["ranked_score"] > ranked[1]["ranked_score"]
    top_fact_time = ranked[0]["hit"].fact.event_time
    assert top_fact_time == "2026-12-25T08:00:00+08:00", "加权后新事实排前"
    # fresh 距今 4 小时（年龄 ≈ 0.17 天）：权重接近 1 但仍按指数衰减
    assert ranked[0]["recency_weight"] == pytest.approx(
        RECENCY_FLOOR + (1 - RECENCY_FLOOR) * 0.5 ** (4 / 24 / 30), abs=1e-3)


# ---------------------------------------------------------------- 检索集成与展示纪律


def test_search_fused_ranks_with_recency_by_default():
    """search_fused 默认按融合分×衰减权重排序；use_recency=False 回到纯融合分。"""
    facts = [
        _fact("fresh", "2026-12-24T08:00:00+08:00"),
        _fact("stale", "2026-06-01T08:00:00+08:00", source_line=3),
    ]
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=5, now=NOW)
    assert hits
    by_id = {h.fact.fact_id: h for h in hits}
    # 同等相关度（同接口同码）：新事实的排序分更高
    assert by_id["fresh"].score > by_id["stale"].score
    assert by_id["stale"].recency_weight < 1.0

    plain = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=5,
                         use_recency=False, now=NOW)
    plain_by_id = {h.fact.fact_id: h for h in plain}
    assert all(h.recency_weight == 1.0 for h in plain)
    # 关闭衰减后两者融合分相同（差距全部来自时序）
    assert plain_by_id["fresh"].score == pytest.approx(plain_by_id["stale"].score)


def test_evidence_card_display_times_untouched():
    """衰减只作用排序分：依据卡里展示的事实时间保持原始值。"""
    from ifh.engine.evidence import build_evidence_cards

    facts = [
        _fact("fresh", "2026-12-24T08:00:00+08:00"),
        _fact("stale", "2026-06-01T08:00:00+08:00", source_line=3),
    ]
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=5, now=NOW)
    cards = build_evidence_cards(hits, facts, top_k=5)
    for card in cards:
        for conclusion in card.conclusions:
            fact = next(f for f in facts if f.fact_id == conclusion.fact_id)
            # 结论展示的时间就是事实原始事件时间，没有被衰减改动
            assert conclusion.occurred_at == fact.event_time
    # 首发/最近出现时间也是原始值
    stale_card = next(c for c in cards if c.recurrence_count >= 2)
    assert stale_card.first_seen_at == "2026-06-01T08:00:00+08:00"
    assert stale_card.last_seen_at == "2026-12-24T08:00:00+08:00"


def test_recency_params_registered():
    """半衰期与地板值登记阈值登记表（可调且留痕）。"""
    entry = next((e for e in THRESHOLD_REGISTRY if e.key == "recency.decay"), None)
    assert entry is not None
    assert "half_life_days=30.0" in entry.value
    assert "floor=0.2" in entry.value
    assert entry.effective_date and entry.basis and entry.reason
    assert RECENCY_HALF_LIFE_DAYS == 30.0
    assert RECENCY_FLOOR == 0.2
