"""任务 35：BM25 打分与归一化测试。

断言组对齐 task.json id 35 的 steps：折算后值域在 0–1、全同分语料不产生除零、
单条命中得 1.0；另加反转口径、分位截断、fts_search 集成与阈值登记。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ifh.engine.bm25 import (
    BM25_QUANTILE_HIGH,
    BM25_QUANTILE_LOW,
    annotate_hits,
    bm25_to_relevance,
    normalize_bm25,
)
from ifh.engine.cluster import THRESHOLD_REGISTRY
from ifh.models import FaultFact
from ifh.storage.store import EvidenceStore


def _fact(fact_id: str, text: str, **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-21T08:00:00+08:00",
        ingest_time="2026-12-21T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text=text,
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop.csv",
        source_line=2,
        batch_date="2026-12-21",
        source_kind="file_drop",
        summary=text[:40],
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


def test_relevance_inversion():
    """bm25 越小越相关 → 反转成越大越相关。"""
    assert bm25_to_relevance(-3.2) == pytest.approx(3.2)
    assert bm25_to_relevance(0.0) == 0.0
    # 反转保持序：-4 < -2 → relevance(-4) > relevance(-2)
    assert bm25_to_relevance(-4.0) > bm25_to_relevance(-2.0)


def test_normalized_values_within_zero_one():
    """折算后值域在 0–1（混合分值语料）。"""
    raw = [-5.0, -3.2, -2.1, -1.4, -0.8, -0.2, 0.0]
    normalized = normalize_bm25(raw)
    assert len(normalized) == len(raw)
    for value in normalized:
        assert 0.0 <= value <= 1.0
    # 越相关分越高，且单调不降（相关度顺序保持）
    assert normalized == sorted(normalized, reverse=True)
    # 最高相关度截断上界得 1.0
    assert normalized[0] == pytest.approx(1.0)


def test_single_hit_gets_one():
    """单条命中得 1.0（唯一相关者就是最相关者）。"""
    assert normalize_bm25([-2.5]) == [1.0]
    # 单条且相关度为 0：没有信息量不给分（确定行为）
    assert normalize_bm25([0.0]) == [0.0]


def test_all_equal_scores_no_division_by_zero():
    """全同分语料不产生除零：分位区间退化 → 确定行为。"""
    # 全同分且相关度 > 0 → 全 1.0
    equal_positive = normalize_bm25([-2.0, -2.0, -2.0, -2.0])
    assert equal_positive == [1.0, 1.0, 1.0, 1.0]
    # 全 0 → 全 0.0
    equal_zero = normalize_bm25([0.0, 0.0, 0.0])
    assert equal_zero == [0.0, 0.0, 0.0]
    # 全同分（相关度为负，bm25 为正）→ 不炸、值域 0–1
    equal_negative = normalize_bm25([1.5, 1.5, 1.5])
    assert all(0.0 <= v <= 1.0 for v in equal_negative)


def test_empty_corpus():
    """空结果集：返回空列表，不抛错。"""
    assert normalize_bm25([]) == []
    assert annotate_hits([]) == []


def test_quantile_clamping_params_registered():
    """折算参数写进配置并记入阈值登记表（便于事后解释）。"""
    assert BM25_QUANTILE_LOW == 0.05
    assert BM25_QUANTILE_HIGH == 0.95
    entry = next((e for e in THRESHOLD_REGISTRY if e.key == "bm25.normalization"), None)
    assert entry is not None, "BM25 归一化必须进阈值登记表"
    assert "quantile_low=0.05" in entry.value
    assert "quantile_high=0.95" in entry.value
    assert entry.effective_date and entry.basis and entry.reason


def test_annotate_hits_sorts_by_relevance_desc():
    """命中注解：relevance/normalized_score 补齐，按相关度降序稳定排序。"""
    hits = [
        {"fact_id": "f-low", "score": -0.5},
        {"fact_id": "f-high", "score": -4.0},
        {"fact_id": "f-mid", "score": -2.0},
    ]
    annotated = annotate_hits(hits)
    assert [row["fact_id"] for row in annotated] == ["f-high", "f-mid", "f-low"]
    for row in annotated:
        assert row["relevance"] == pytest.approx(-row["score"])
        assert 0.0 <= row["normalized_score"] <= 1.0
    assert annotated[0]["normalized_score"] == pytest.approx(1.0)


def test_fts_search_returns_normalized_scores(store):
    """fts_search 集成：命中带 relevance 与 normalized_score，值域 0–1。"""
    store.insert_fact(_fact("f1", "数据库连接超时，等待 30 秒后仍未获得连接"))
    store.insert_fact(_fact("f2", "连接超时", summary="连接超时",
                            interface_code="LIS-REPORT-QUERY", raw_error_code=""))
    store.insert_fact(_fact("f3", "报告回传缺少必填字段 reportType",
                            interface_code="LIS-REPORT-QUERY", raw_error_code=""))
    hits = store.fts_search("连接超时")
    assert hits, "应命中连接超时相关事实"
    for hit in hits:
        assert "relevance" in hit and "normalized_score" in hit
        assert 0.0 <= hit["normalized_score"] <= 1.0
    # 命中的是含「连接超时」token 的事实；无关事实（f3）不被拉进来
    by_id = {hit["fact_id"]: hit for hit in hits}
    assert "f1" in by_id and "f2" in by_id
    assert "f3" not in by_id