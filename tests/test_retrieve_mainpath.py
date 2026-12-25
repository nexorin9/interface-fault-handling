"""任务 10：多路检索融合与依据卡组装主路径测试（核心 M4）。

断言组对齐 task.json id 10 的 steps：三路打分通道接入统一检索入口、四过滤面 +
top-k 签名、依据卡组装主路径（结论 + 出处 + 复发）、每条结论带
(source_ref, source_line)、端到端真实形状查询产出 out/evidence_cards.json。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import List

import pytest

from ifh.adapters.file_drop import FileDropAdapter
from ifh.engine.retrieve import FusedHit, build_cards_from_query, search_fused
from ifh.engine.semantic import SemanticScorer, _UnavailableBackend
from ifh.models import FaultFact

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"


def _corpus() -> List[FaultFact]:
    """真实形状语料：投递样例采集出的事实 + 补录的历史处置先例。"""
    from dataclasses import replace

    result = FileDropAdapter(SAMPLE_CSV).collect_detail()
    facts = [
        replace(
            FaultFact.from_event(f"fact-{i}", event, summary=event.error_text),
            handled_by="E1001",
        )
        for i, event in enumerate(result.events)
    ]
    # 历史处置先例：同接口同码、带出处与结论（可被检索命中）
    facts.append(FaultFact(
        fact_id="fact-prior-conn",
        event_time="2026-11-01T08:00:00+08:00",
        ingest_time="2026-11-01T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="调用 HIS 订单提交接口时数据库连接超时，TNS 握手失败",
        payload_digest="a1b2c3d4e5f6a7b8",
        payload_shape="order_type",
        source_ref="TK-EXAMPLE-0301",
        source_line=7,
        batch_date="2026-11-01",
        source_kind="manual",
        summary="上次补了中间件到 HIS 的网络白名单后解决",
        handled_by="E2002",
    ))
    return facts


def test_search_fused_returns_three_channel_scores():
    """三路打分通道接入统一检索入口：每条命中带 bm25/semantic/entity 通道分。"""
    facts = _corpus()
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", keyword="连接超时", top_k=5)
    assert hits, "应命中历史先例"
    for hit in hits:
        assert isinstance(hit, FusedHit)
        channels = hit.channel_scores
        assert set(channels) == {"bm25", "semantic", "entity"}
        # 语义通道未配置 → None（不可用标记，不是 0 分）
        assert channels["semantic"] is None
        # 实体通道：同接口命中 → 有加权
        assert channels["entity"] >= 0.0
        assert 0.0 <= channels["bm25"] <= 1.0


def test_semantic_channel_wired_when_available():
    """语义通道可用时接入：通道分为 0–1 有效值（查询用与事实全相关的文案，
    语义分过阈值 0.3 的闸门——闸门行为本身由任务 38 的 test_fusion_rank 断言）。"""
    facts = _corpus()
    scorer = SemanticScorer()  # 默认 local_tf 离线替身（测试用）
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT",
                        keyword="调用 HIS 订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
                        top_k=5, semantic_scorer=scorer)
    assert hits
    scored = [h for h in hits if h.channel_scores["semantic"] is not None]
    assert scored, "语义通道可用且过阈值时不应全被拦"
    for hit in scored:
        assert 0.0 <= hit.channel_scores["semantic"] <= 1.0


def test_semantic_unavailable_marks_none_not_zero():
    """语义通道不可用：通道分 None（融合层按「本次未用语义」处理，不按 0 分淘汰）。"""
    facts = _corpus()
    scorer = SemanticScorer(backend=_UnavailableBackend("嵌入端点未配置"))
    hits = search_fused(facts, keyword="连接超时", top_k=5, semantic_scorer=scorer)
    for hit in hits:
        assert hit.channel_scores["semantic"] is None
        assert any("语义通道不可用" in r for r in hit.reasons)


def test_four_filter_faces_composable():
    """四过滤面（接口码/标准化错误码/关键词/批次）可组合。"""
    facts = _corpus()
    by_interface = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=50)
    assert all(h.fact.interface_code == "HIS-ORDER-SUBMIT" for h in by_interface)
    by_code = search_fused(facts, normalized_error_code="CONN_TIMEOUT", top_k=50)
    assert all(h.fact.normalized_error_code == "CONN_TIMEOUT" for h in by_code)
    by_batch = search_fused(facts, batch_date="2026-12-01", top_k=50)
    assert all(h.fact.batch_date == "2026-12-01" for h in by_batch)
    combined = search_fused(facts, interface_code="HIS-ORDER-SUBMIT",
                            normalized_error_code="CONN_TIMEOUT", top_k=50)
    assert combined
    for hit in combined:
        assert hit.fact.interface_code == "HIS-ORDER-SUBMIT"
        assert hit.fact.normalized_error_code == "CONN_TIMEOUT"
    # 组合过滤是交集：不大于单面
    assert len(combined) <= len(by_interface)


def test_top_k_and_stable_sort():
    """top-k 截断；同分按事件时间倒序、source_line 升序稳定排序。"""
    facts = _corpus()
    hits = search_fused(facts, interface_code="HIS-ORDER-SUBMIT", top_k=3)
    assert len(hits) <= 3
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)
    # 同分样例：事件时间倒序
    tied = [h for i, h in enumerate(hits[:-1]) if h.score == hits[i + 1].score]
    for first, second in zip(tied, tied[1:]):
        assert first.fact.event_time >= second.fact.event_time


def test_threshold_drops_low_score_candidates():
    """阈值纪律沿用：低于阈值的候选直接淘汰，不进结果。"""
    facts = _corpus()
    strict = search_fused(facts, keyword="连接超时", threshold=0.99, top_k=50)
    loose = search_fused(facts, keyword="连接超时", threshold=0.0, top_k=50)
    assert len(strict) <= len(loose)
    for hit in strict:
        assert hit.score >= 0.99


def test_evidence_cards_every_conclusion_has_locator():
    """依据卡主路径：每条结论带 (source_ref, source_line)，可点回原始记录（R1）。"""
    facts = _corpus()
    hits, cards, summary = build_cards_from_query(
        facts, interface_code="HIS-ORDER-SUBMIT", keyword="连接超时", top_k=5,
    )
    assert hits and cards
    assert summary["hit_count"] == len(hits)
    conclusion_count = 0
    for card in cards:
        for conclusion in card.conclusions:
            conclusion_count += 1
            assert conclusion.source_ref, "结论必须有出处"
            assert conclusion.source_line >= 1, "结论必须带行号"
            # 出处能点回语料里的真实事实
            fact = next(f for f in facts if f.fact_id == conclusion.fact_id)
            assert fact.source_ref == conclusion.source_ref
            assert fact.source_line == conclusion.source_line
    assert conclusion_count >= 1
    # 复发信息：先例事实参与 recurrence 统计
    conn_cards = [c for c in cards if c.interface_code == "HIS-ORDER-SUBMIT"]
    assert conn_cards
    assert all(c.recurrence_count >= 1 for c in conn_cards)


def test_conclusions_without_source_excluded_and_counted():
    """缺出处的结论被剔除并计入 unusable_conclusions，不悄悄少给。"""
    facts = _corpus()
    # 造一条无出处事实并让它进入命中
    no_source = FaultFact(
        fact_id="fact-no-source",
        event_time="2026-11-02T08:00:00+08:00",
        ingest_time="2026-11-02T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="数据库连接超时（出处缺失的补录）",
        payload_digest="ffffffffffffffff",
        payload_shape="",
        source_ref="",
        source_line=0,
        batch_date="2026-11-02",
        source_kind="manual",
        card_eligible=False,
        summary="无出处结论",
    )
    facts.append(no_source)
    hits, cards, _ = build_cards_from_query(
        facts, interface_code="HIS-ORDER-SUBMIT", keyword="连接超时", top_k=10,
    )
    hit_ids = {h.fact.fact_id for h in hits}
    if "fact-no-source" in hit_ids:
        total_unusable = sum(c.unusable_conclusions for c in cards)
        assert total_unusable >= 1
        for card in cards:
            assert all(c.fact_id != "fact-no-source" for c in card.conclusions)


def test_end_to_end_chinese_long_sentence_query_writes_artifact(tmp_path):
    """端到端真实形状查询：从一段中文长句错误文案出发检索到历史先例并产出依据卡，
    输出 out/evidence_cards.json。"""
    facts = _corpus()
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    hits, cards, summary = build_cards_from_query(
        facts,
        keyword="调用 HIS 订单提交接口时数据库连接超时，等待 30 秒后仍未获得连接",
        top_k=5,
    )
    payload = {
        "generated_at": summary.get("generated_at", "2026-12-22T09:00:00+08:00"),
        "query": {"keyword": "调用 HIS 订单提交接口时数据库连接超时", "top_k": 5},
        "hit_count": summary["hit_count"],
        "no_precedent": summary["no_precedent"],
        "degraded": summary["degraded"],
        "cards": [card.to_dict() for card in cards],
    }
    artifact = out_dir / "evidence_cards.json"
    artifact.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

    assert artifact.is_file()
    loaded = json.loads(artifact.read_text(encoding="utf-8"))
    assert loaded["hit_count"] > 0, "中文长句查询应命中历史先例"
    assert loaded["cards"], "应产出依据卡"
    for card in loaded["cards"]:
        for conclusion in card["conclusions"]:
            assert conclusion["source_ref"]
            assert conclusion["source_line"] >= 1


def test_cli_search_uses_fused_mainpath(tmp_path):
    """CLI search 走统一检索主路径：产物含通道分样例与降级标记。"""
    from ifh import cli

    facts = _corpus()
    result = cli.search(facts, str(tmp_path), interface_code="HIS-ORDER-SUBMIT",
                        keyword="连接超时", top_k=5)
    payload = result["summary"]
    assert payload["hit_count"] > 0
    assert "channel_scores_sample" in payload
    assert payload["degraded"] is True  # 未配置语义通道 → 降级标记
    artifact = tmp_path / "evidence_cards.json"
    assert artifact.is_file()
    on_disk = json.loads(artifact.read_text(encoding="utf-8"))
    assert on_disk["hit_count"] == payload["hit_count"]