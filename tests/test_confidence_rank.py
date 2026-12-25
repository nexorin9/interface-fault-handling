"""任务 25：候选簇置信度排序与阈值配置测试。

断言组对齐 task.json id 25 的 steps：同分并列时按 event_time 倒序稳定排序；
阈值边界取等号时行为明确；低置信簇不自动合并且标「需人工裁定」；
阈值与权重变更留痕（登记表含生效日期与理由）。
"""

from __future__ import annotations

from typing import Any, Dict, List

import pytest

from ifh.engine.cluster import (
    CONFIDENCE_MERGE_THRESHOLD,
    CONFIDENCE_WEIGHTS,
    THRESHOLD_REGISTRY,
    RankedCluster,
    compute_confidence,
    rank_clusters,
    threshold_registry_text,
)


def _candidate(cluster_id: str, breakdown: Dict[str, float], *, event_time: str = "",
               member_count: int = 1, note: str = "") -> Dict[str, Any]:
    return {
        "cluster_id": cluster_id,
        "breakdown": breakdown,
        "representative_event_time": event_time,
        "member_count": member_count,
        "note": note,
    }


FULL_BREAKDOWN = {"lexical": 1.0, "model": 1.0, "entity": 1.0, "digest": 1.0}


def test_confidence_is_weighted_sum_with_missing_components_zero():
    """置信度构成：分量 × 权重求和；缺分量按 0 计，不自动补造。"""
    full = compute_confidence(FULL_BREAKDOWN)
    assert full == pytest.approx(1.0)  # 0.35+0.30+0.20+0.15 = 1.0

    partial = compute_confidence({"lexical": 0.8, "model": 0.6})
    expected = 0.8 * CONFIDENCE_WEIGHTS.lexical + 0.6 * CONFIDENCE_WEIGHTS.model
    assert partial == pytest.approx(expected)

    # 权重和为 1：置信度恒在 0–1
    assert sum(CONFIDENCE_WEIGHTS.as_dict().values()) == pytest.approx(1.0)
    assert 0.0 <= partial <= 1.0


def test_ties_sorted_by_event_time_desc_stably():
    """同分并列时按 event_time 倒序稳定排序（新簇在前），再按簇号保证确定性。"""
    candidates = [
        _candidate("lex-c", {"lexical": 0.6}, event_time="2026-12-01T08:00:00+08:00"),
        _candidate("lex-a", {"lexical": 0.6}, event_time="2026-12-09T08:00:00+08:00"),
        _candidate("lex-b", {"lexical": 0.6}, event_time="2026-12-05T08:00:00+08:00"),
        _candidate("lex-d", {"lexical": 0.9}, event_time="2026-11-01T08:00:00+08:00"),
    ]
    ranked = rank_clusters(candidates)
    # 置信度降序优先：lex-d 的 lexical=0.9 → 0.315，高于其余三个的 0.21
    assert ranked[0].cluster_id == "lex-d"
    # 其余三个同分（lexical=0.6 → 0.21）→ 事件时间倒序：12-09 > 12-05 > 12-01
    assert [r.cluster_id for r in ranked[1:]] == ["lex-a", "lex-b", "lex-c"]


def test_threshold_boundary_equal_behavior_explicit():
    """阈值边界取等号时行为明确：confidence == threshold 自动归并（>= 语义）。"""
    cand = _candidate("lex-eq", {"lexical": 0.8, "model": 0.5})
    exact = compute_confidence(cand["breakdown"])

    # 恰好等于阈值 → 归并
    ranked = rank_clusters([cand], threshold=exact)
    assert ranked[0].confidence == pytest.approx(exact)
    assert ranked[0].auto_merge is True, "取等号应自动归并（>= 阈值）"
    assert ranked[0].needs_human is False

    # 高出任意小量 → 不归并（边界行为确定，不靠浮点运气）
    ranked2 = rank_clusters([cand], threshold=exact + 1e-9)
    assert ranked2[0].auto_merge is False
    assert ranked2[0].needs_human is True


def test_low_confidence_clusters_not_auto_merged_marked_for_human():
    """低置信簇不自动合并，标「需人工裁定」。"""
    candidates = [
        _candidate("lex-high", FULL_BREAKDOWN, event_time="2026-12-10T08:00:00+08:00"),
        _candidate("lex-low", {"lexical": 0.3}, event_time="2026-12-09T08:00:00+08:00",
                   note="词法仅命中模板族"),
    ]
    ranked = rank_clusters(candidates)
    high = next(r for r in ranked if r.cluster_id == "lex-high")
    low = next(r for r in ranked if r.cluster_id == "lex-low")
    assert high.auto_merge is True and high.needs_human is False
    assert low.auto_merge is False and low.needs_human is True
    assert low.confidence < CONFIDENCE_MERGE_THRESHOLD


def test_threshold_registry_has_date_basis_reason():
    """阈值与权重变更登记：每条含生效日期、依据、理由（改动须留痕）。"""
    assert THRESHOLD_REGISTRY, "阈值登记表不应为空"
    keys = {entry.key for entry in THRESHOLD_REGISTRY}
    assert "confidence.weights" in keys
    assert "confidence.merge_threshold" in keys
    assert "lexical.weights" in keys
    for entry in THRESHOLD_REGISTRY:
        assert entry.effective_date.strip(), f"{entry.key} 缺生效日期"
        assert entry.basis.strip(), f"{entry.key} 缺依据"
        assert entry.reason.strip(), f"{entry.key} 缺理由"
        assert entry.value.strip()
    text = threshold_registry_text()
    assert "confidence.merge_threshold" in text and "2026-12-21" in text


def test_ranked_cluster_serialization_for_products():
    """排序结果可序列化进产物（界面与台账要展示置信度构成）。"""
    ranked = rank_clusters([_candidate("lex-x", {"lexical": 0.8, "digest": 1.0},
                                       event_time="2026-12-08T08:00:00+08:00", member_count=3)])
    payload = ranked[0].to_dict()
    assert payload["cluster_id"] == "lex-x"
    assert 0.0 <= payload["confidence"] <= 1.0
    assert payload["breakdown"]["lexical"] == 0.8
    assert payload["member_count"] == 3
    assert isinstance(payload["auto_merge"], bool)


def test_default_threshold_matches_registry():
    """缺省阈值与登记表一致（配置不漂移）。"""
    entry = next(e for e in THRESHOLD_REGISTRY if e.key == "confidence.merge_threshold")
    assert float(entry.value) == CONFIDENCE_MERGE_THRESHOLD
    weights_entry = next(e for e in THRESHOLD_REGISTRY if e.key == "confidence.weights")
    for name, value in CONFIDENCE_WEIGHTS.as_dict().items():
        assert f"{name}={value}" in weights_entry.value