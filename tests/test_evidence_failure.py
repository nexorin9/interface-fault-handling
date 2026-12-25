"""任务 42：出处失效与检索歧义失败路径测试。

断言组对齐 task.json id 42 的 steps：文件被删、行号越界、内容被改、命中歧义
事实四种各有断言；卡片不给出无出处的结论，失效与歧义都显式降级。
"""

from __future__ import annotations

from pathlib import Path
from typing import List

import pytest

from ifh.engine.evidence import (
    build_evidence_cards,
    build_evidence_cards_safe,
    detect_attribution_ambiguity,
    lookup_source_line,
    mark_attribution_pending,
    verify_card_sources,
    verify_source_content,
)
from ifh.engine.retrieve import RetrievalHit
from ifh.models import FaultFact

SOURCE_DIR_NAME = "sources"


def _fact(fact_id: str, *, interface_code: str = "HIS-ORDER-SUBMIT",
          raw_error_code: str = "ORA-12154", normalized: str = "CONN_TIMEOUT",
          digest: str = "d1d2d3d4d5d6d7d8", source_ref: str = "drop.csv",
          source_line: int = 2, error_text: str = "数据库连接超时") -> FaultFact:
    return FaultFact(
        fact_id=fact_id,
        event_time="2026-12-26T08:00:00+08:00",
        ingest_time="2026-12-26T08:05:00+08:00",
        interface_code=interface_code,
        caller_system="HIS",
        raw_error_code=raw_error_code,
        normalized_error_code=normalized,
        error_text=error_text,
        payload_digest=digest,
        payload_shape="order_type",
        source_ref=source_ref,
        source_line=source_line,
        batch_date="2026-12-26",
        source_kind="file_drop",
        summary="补白名单后解决",
        handled_by="E2002",
    )


def _source_file(tmp_path: Path, line2_interface: str = "HIS-ORDER-SUBMIT") -> Path:
    """构造出处文件：表头 + 两行数据（第 2 行是事实指向的记录）。"""
    sources = tmp_path / SOURCE_DIR_NAME
    sources.mkdir(exist_ok=True)
    src = sources / "drop.csv"
    content = (
        "日志时间,接口编码,错误码,错误描述,请求报文\r\n"
        f"2026-12-25T08:00:00+08:00,{line2_interface},ORA-12154,数据库连接超时,\"{{\"\"order_type\"\":\"\"OUTPATIENT\"\"}}\"\r\n"
        "2026-12-26T08:00:00+08:00,HIS-ORDER-SUBMIT,ORA-12154,数据库连接超时复发,\"{\"\"order_type\"\":\"\"INPATIENT\"\"}\"\r\n"
    )
    src.write_bytes(content.encode("utf-8"))
    return sources


def _hits(facts: List[FaultFact]) -> List[RetrievalHit]:
    return [RetrievalHit(fact=f, score=0.85, reasons=["测试"]) for f in facts]


# ---------------------------------------------------------------- 出处失效


def test_source_file_deleted_marks_card_invalid(tmp_path):
    """文件被删：卡片标「出处失效」并给出可核对的失效原因，needs_human 置位。"""
    sources = _source_file(tmp_path)
    fact = _fact("f1")
    cards = build_evidence_cards_safe(_hits([fact]), [fact], search_dirs=[sources])
    assert cards and not cards[0].source_issues

    # 删除源文件后重新校验
    (sources / "drop.csv").unlink()
    cards2 = verify_card_sources(cards, [fact], search_dirs=[sources])
    card = cards2[0]
    assert card.source_issues, "出处失效必须显式记录"
    assert card.source_issues[0]["failure_code"] == "SOURCE_FILE_NOT_FOUND"
    assert "出处失效" in card.summary
    assert card.needs_human is True
    # 结论不悄悄消失（仍列出，但标失效）
    assert len(card.conclusions) == 1


def test_line_out_of_range_marks_card_invalid(tmp_path):
    """行号越界：失效原因带源文件实际行数，可核对。"""
    sources = _source_file(tmp_path)
    fact = _fact("f1", source_line=99)
    cards = build_evidence_cards_safe(_hits([fact]), [fact], search_dirs=[sources])
    card = cards[0]
    assert card.source_issues
    assert card.source_issues[0]["failure_code"] == "SOURCE_LINE_OUT_OF_RANGE"
    assert "出处失效" in card.summary
    assert card.needs_human is True


def test_content_changed_marks_card_invalid(tmp_path):
    """内容被改：行号在但接口码对不上 → CONTENT_CHANGED 显式降级。"""
    # 源文件第 2 行被改成别的接口（覆盖/错位场景）
    sources = _source_file(tmp_path, line2_interface="LIS-REPORT-QUERY")
    fact = _fact("f1", interface_code="HIS-ORDER-SUBMIT")
    cards = build_evidence_cards_safe(_hits([fact]), [fact], search_dirs=[sources])
    card = cards[0]
    assert card.source_issues, "内容已变必须显式降级"
    assert card.source_issues[0]["failure_code"] == "CONTENT_CHANGED"
    assert "内容已变" in card.source_issues[0]["message"]
    assert card.needs_human is True

    # 校验函数本身：内容对得上 → 无问题（独立目录，避免覆盖上面的被改场景）
    good_root = tmp_path / "good"
    good_root.mkdir()
    good_sources = _source_file(good_root, "HIS-ORDER-SUBMIT")
    lookup = lookup_source_line("drop.csv", 2, search_dirs=[good_sources])
    assert verify_source_content(lookup, fact) is None


def test_no_conclusion_without_source_is_emitted():
    """卡片不给出无出处的结论：缺出处结论在组装阶段就被剔除（R1 双保险）。"""
    fact_no_source = _fact("f-no", source_ref="", source_line=0)
    fact_ok = _fact("f-ok")
    hits = _hits([fact_no_source, fact_ok])
    cards = build_evidence_cards(hits, [fact_no_source, fact_ok], top_k=5)
    for card in cards:
        for conclusion in card.conclusions:
            assert conclusion.source_ref and conclusion.source_line >= 1
    total_unusable = sum(card.unusable_conclusions for card in cards)
    assert total_unusable >= 1


# ---------------------------------------------------------------- 归属歧义


def test_attribution_ambiguity_detection():
    """歧义检测：同一摘要命中多个接口码 → 归属不明；空摘要不参与。"""
    facts = [
        _fact("f1", interface_code="HIS-ORDER-SUBMIT", digest="shared"),
        _fact("f2", interface_code="LIS-REPORT-QUERY", digest="shared"),
        _fact("f3", interface_code="HIS-ORDER-SUBMIT", digest=""),   # 空摘要
        _fact("f4", interface_code="HIS-ORDER-SUBMIT", digest="uniq"),
    ]
    ambiguous = detect_attribution_ambiguity(facts)
    assert "shared" in ambiguous
    assert ambiguous["shared"] == {"HIS-ORDER-SUBMIT", "LIS-REPORT-QUERY"}
    assert "" not in ambiguous and "uniq" not in ambiguous


def test_ambiguous_fact_hit_marks_card_pending(tmp_path):
    """检索命中归属歧义事实：卡片标「归属待裁定」，该条不参与自动归簇。"""
    fact_a = _fact("f-a", interface_code="HIS-ORDER-SUBMIT", digest="shared-digest")
    fact_b = _fact("f-b", interface_code="LIS-REPORT-QUERY", digest="shared-digest",
                   raw_error_code="ORA-12535", normalized="CONN_TIMEOUT")
    facts = [fact_a, fact_b]
    # 本用例聚焦歧义标注，不做出处校验（不传 search_dirs）
    cards = build_evidence_cards_safe(_hits(facts), facts)
    # 同摘要跨接口 → 两张卡都标归属待裁定
    pending_cards = [c for c in cards if c.attribution_pending]
    assert len(pending_cards) == 2
    for card in pending_cards:
        assert card.needs_human is True
        assert "归属待裁定" in card.summary
        for conclusion in card.conclusions:
            assert "归属待裁定" in conclusion.note
            assert "不参与自动归簇" in conclusion.note


def test_non_ambiguous_cards_not_marked(tmp_path):
    """摘要唯一的卡片不受歧义标注影响。"""
    sources = _source_file(tmp_path)
    fact = _fact("f-unique", digest="unique-digest")
    cards = build_evidence_cards_safe(_hits([fact]), [fact], search_dirs=[sources])
    assert cards
    for card in cards:
        assert card.attribution_pending is False
        assert all("归属待裁定" not in c.note for c in card.conclusions)


def test_mark_attribution_pending_function_directly():
    """标注函数可独立调用（UI/写回路径复用同一口径）。"""
    fact_a = _fact("f-a", interface_code="HIS-ORDER-SUBMIT", digest="dx")
    fact_b = _fact("f-b", interface_code="LIS-REPORT-QUERY", digest="dx")
    cards = build_evidence_cards(_hits([fact_a, fact_b]), [fact_a, fact_b], top_k=5)
    marked = mark_attribution_pending(cards, [fact_a, fact_b])
    assert all(card.attribution_pending for card in marked)
    assert all(card.needs_human for card in marked)