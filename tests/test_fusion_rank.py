"""任务 38：三路融合与阈值纪律测试。

断言组对齐 task.json id 38 的 steps：语义被阈值淘汰的样例不出现在结果里、
融合值恒在 0–1、降级分支标注正确；另加融合公式与源产品口径一致、
max_possible 按三路上限计算、基线分保留供对拍。
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from ifh.adapters.file_drop import FileDropAdapter
from ifh.engine.cluster import THRESHOLD_REGISTRY
from ifh.engine.entity_link import ENTITY_BOOST_CAP
from ifh.engine.retrieve import (
    BM25_CHANNEL_MAX,
    BRANCH_FUSED,
    BRANCH_LEXICAL_ENTITY,
    ENTITY_CHANNEL_MAX,
    MAX_POSSIBLE,
    SEMANTIC_GATE_THRESHOLD,
    SEMANTIC_CHANNEL_MAX,
    FusedHit,
    build_cards_from_query,
    fuse_channel_scores,
    search_fused,
)
from ifh.engine.semantic import SemanticScorer, _UnavailableBackend
from ifh.models import FaultFact

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"


def _corpus() -> List[FaultFact]:
    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    return [
        FaultFact.from_event(f"fact-{i}", event, summary=event.error_text)
        for i, event in enumerate(result.events)
    ]


# ---------------------------------------------------------------- 融合公式


def test_max_possible_from_three_channel_caps():
    """max_possible 按三路上限计算（语义 1.0 + BM25 1.0 + 实体 0.5 = 2.5）。"""
    assert SEMANTIC_CHANNEL_MAX == 1.0
    assert BM25_CHANNEL_MAX == 1.0
    assert ENTITY_CHANNEL_MAX == ENTITY_BOOST_CAP == 0.5
    assert MAX_POSSIBLE == pytest.approx(2.5)


def test_fusion_formula_matches_source():
    """融合公式照抄源产品：combined = min((semantic + bm25 + entity) / max_possible, 1.0)。"""
    combined, branch = fuse_channel_scores({"semantic": 0.8, "bm25": 0.6, "entity": 0.5})
    assert branch == BRANCH_FUSED
    assert combined == pytest.approx(min((0.8 + 0.6 + 0.5) / 2.5, 1.0))

    # 上限截断：三通道全满 → 1.0，不超过
    full, _ = fuse_channel_scores({"semantic": 1.0, "bm25": 1.0, "entity": 0.5})
    assert full == pytest.approx(1.0)

    # 全零 → 0.0
    zero, _ = fuse_channel_scores({"semantic": 0.0, "bm25": 0.0, "entity": 0.0})
    assert zero == pytest.approx(0.0)


def test_fused_values_always_within_zero_one():
    """融合值恒在 0–1（任意通道输入组合）。"""
    import itertools
    import random

    rng = random.Random(42)
    for _ in range(200):
        channels = {
            "semantic": rng.choice([None, rng.uniform(0, 1)]),
            "bm25": rng.uniform(0, 1),
            "entity": rng.uniform(0, ENTITY_CHANNEL_MAX),
        }
        combined, _ = fuse_channel_scores(channels)
        assert 0.0 <= combined <= 1.0


def test_semantic_unavailable_takes_lexical_entity_branch():
    """语义通道不可用：走「纯词法+实体」融合分支并标注「本次未用语义」。"""
    combined, branch = fuse_channel_scores({"semantic": None, "bm25": 0.9, "entity": 0.3})
    assert branch == BRANCH_LEXICAL_ENTITY
    assert "本次未用语义" in branch
    # (0.9 + 0.3) / (1.0 + 0.5) = 0.8
    assert combined == pytest.approx(0.8)
    # 不可用不按 0 分参与三路桥：None 与 0.0 的融合结果不同
    zero_combined, _ = fuse_channel_scores({"semantic": 0.0, "bm25": 0.9, "entity": 0.3})
    assert zero_combined != pytest.approx(combined)


# ---------------------------------------------------------------- 阈值纪律


def test_semantic_gate_drops_low_score_candidates():
    """语义被阈值淘汰的样例不出现在结果里（先卡语义再融合）。

    构造确定性语料：凭据无效事实的基线分过阈值（接口码命中 0.5 ≥ 0.3），
    但与「数据库连接超时」查询的语义分远低于 0.3——必须被语义闸门淘汰；
    连接超时事实语义分高，保留。无 scorer 的对照组里凭据事实在结果中
    （证明淘汰是语义闸门带来的增量，不是基线阈值顺手拦的）。
    """
    conn_fact = FaultFact(
        fact_id="fact-conn", event_time="2026-12-23T08:00:00+08:00",
        ingest_time="2026-12-23T08:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS", raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
        error_text="调用订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
        payload_digest="a1", payload_shape="order_type", source_ref="drop.csv",
        source_line=2, batch_date="2026-12-23", summary="数据库连接超时",
    )
    cred_fact = FaultFact(
        fact_id="fact-cred", event_time="2026-12-23T09:00:00+08:00",
        ingest_time="2026-12-23T09:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS", raw_error_code="ORA-01017", normalized_error_code="INVALID_CREDENTIAL",
        error_text="用户名/口令无效，请核对只读服务账号口令轮换记录",
        payload_digest="b2", payload_shape="order_type", source_ref="drop.csv",
        source_line=3, batch_date="2026-12-23", summary="凭据无效",
    )
    facts = [conn_fact, cred_fact]
    scorer = SemanticScorer()  # local_tf 离线替身

    gated = search_fused(facts, interface_code="HIS-ORDER-SUBMIT",
                         keyword="数据库连接超时", top_k=50, semantic_scorer=scorer)
    gated_ids = {h.fact.fact_id for h in gated}
    assert "fact-conn" in gated_ids, "语义相关的连接超时事实应保留"
    assert "fact-cred" not in gated_ids, "语义分低于阈值的凭据事实必须被闸门淘汰"
    for hit in gated:
        assert hit.channel_scores["semantic"] is not None
        assert hit.channel_scores["semantic"] >= SEMANTIC_GATE_THRESHOLD

    # 对照组：无语义通道时基线阈值更宽，凭据事实会进结果（接口码命中 0.5 ≥ 0.3）
    unfiltered = search_fused(facts, interface_code="HIS-ORDER-SUBMIT",
                              keyword="数据库连接超时", top_k=50, semantic_scorer=None)
    unfiltered_ids = {h.fact.fact_id for h in unfiltered}
    assert "fact-cred" in unfiltered_ids, "对照里基线阈值拦不住凭据事实——淘汰确由语义闸门带来"
    assert len(gated_ids) < len(unfiltered_ids)


def test_gate_threshold_registered():
    """语义阈值与融合公式登记阈值登记表（改动留痕）。"""
    entry = next((e for e in THRESHOLD_REGISTRY if e.key == "fusion.formula"), None)
    assert entry is not None
    assert "semantic_gate=0.3" in entry.value
    assert "2.5" in entry.value
    assert entry.effective_date and entry.basis and entry.reason
    assert SEMANTIC_GATE_THRESHOLD == 0.3


# ---------------------------------------------------------------- 主路径集成


def test_search_fused_ranks_by_fused_score_with_baseline_kept():
    """统一入口按融合分排序，基线分保留（任务 41 对拍用）。"""
    facts = _corpus()
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", keyword="连接超时", top_k=10)
    assert hits
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)
    for hit in hits:
        assert hit.branch in (BRANCH_FUSED, BRANCH_LEXICAL_ENTITY)
        assert 0.0 <= hit.score <= 1.0
        assert hit.baseline_score >= 0.0


def test_degraded_branch_annotated_in_hits_and_cards():
    """语义通道不可用：命中标注降级分支，依据卡 degraded 标记一致。"""
    facts = _corpus()
    scorer = SemanticScorer(backend=_UnavailableBackend("嵌入端点未配置"))
    hits, cards, summary = build_cards_from_query(
        facts, interface_code="HIS-ORDER-SUBMIT", keyword="连接超时",
        top_k=5, semantic_scorer=scorer,
    )
    assert hits
    for hit in hits:
        assert hit.branch == BRANCH_LEXICAL_ENTITY
        assert hit.channel_scores["semantic"] is None
        assert any("语义通道不可用" in r for r in hit.reasons)
    assert summary["degraded"] is True
    for card in cards:
        assert card.degraded is True
        assert "本次未用模型" in card.summary or "未用模型" in card.summary


def test_fused_hit_serialization():
    """FusedHit 可序列化进产物（界面与台账展示通道分与分支）。"""
    facts = _corpus()
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=3)
    payload = hits[0].to_dict()
    assert set(payload["channel_scores"]) == {"bm25", "semantic", "entity"}
    assert "baseline_score" in payload and "branch" in payload
    assert 0.0 <= payload["score"] <= 1.0