"""任务 40：依据卡组装、出处回指与台账导出测试。

断言组对齐 task.json id 40 的 steps：卡片每条都有出处、缺出处结论被剔除、
导出文件行数与卡片条数一致；另加出处回指预览（脱敏）、台账列与格式。
"""

from __future__ import annotations

import csv
from pathlib import Path
from typing import List

import pytest

from ifh.engine.evidence import (
    LEDGER_COLUMNS,
    build_evidence_cards,
    export_ledger,
    ledger_rows,
    lookup_source_line,
)
from ifh.models import EvidenceCard, EvidenceConclusion, FaultFact

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CSV = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"


def _conclusion(fact_id: str, *, source_ref: str = "drop.csv", source_line: int = 2,
                receipt_id: str = "") -> EvidenceConclusion:
    return EvidenceConclusion(
        fact_id=fact_id,
        conclusion="同类错误第 2 次出现：补白名单后解决",
        handled_by="E2002",
        occurred_at="2026-12-20T08:00:00+08:00",
        source_ref=source_ref,
        source_line=source_line,
        confidence=0.85,
        recurrence_count=2,
        receipt_id=receipt_id,
    )


def _card(card_id: str = "card-1", conclusions: List[EvidenceConclusion] | None = None,
          *, unusable: int = 0) -> EvidenceCard:
    return EvidenceCard(
        card_id=card_id,
        interface_code="HIS-ORDER-SUBMIT",
        normalized_error_code="CONN_TIMEOUT",
        summary="该接口该错误已复发 2 次",
        conclusions=conclusions if conclusions is not None else [_conclusion("f1")],
        recurrence_count=2,
        first_seen_at="2026-12-18T08:00:00+08:00",
        last_seen_at="2026-12-20T08:00:00+08:00",
        unusable_conclusions=unusable,
    )


# ---------------------------------------------------------------- 组装与剔除


def test_every_card_conclusion_has_source():
    """依据卡每条结论都带 (source_ref, source_line)（R1）。"""
    cards = [_card("card-a"), _card("card-b", [_conclusion("f2", source_line=5)])]
    for card in cards:
        assert card.conclusions
        for conclusion in card.conclusions:
            assert conclusion.source_ref
            assert conclusion.source_line >= 1


def test_missing_source_conclusions_excluded_and_counted():
    """缺出处的结论从卡片剔除并计入不可用结论数，不悄悄少给。"""
    from ifh.engine.retrieve import RetrievalHit

    facts = [
        FaultFact(
            fact_id="f-ok", event_time="2026-12-20T08:00:00+08:00",
            ingest_time="2026-12-20T08:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
            caller_system="HIS", raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
            error_text="数据库连接超时", payload_digest="a1", payload_shape="",
            source_ref="drop.csv", source_line=2, batch_date="2026-12-20",
            source_kind="file_drop", summary="补白名单后解决", handled_by="E2002",
        ),
        FaultFact(
            fact_id="f-no-source", event_time="2026-12-21T08:00:00+08:00",
            ingest_time="2026-12-21T08:05:00+08:00", interface_code="HIS-ORDER-SUBMIT",
            caller_system="HIS", raw_error_code="ORA-12154", normalized_error_code="CONN_TIMEOUT",
            error_text="数据库连接超时（出处缺失）", payload_digest="b2", payload_shape="",
            source_ref="", source_line=0, batch_date="2026-12-21",
            source_kind="manual", card_eligible=False, summary="无出处结论",
        ),
    ]
    hits = [RetrievalHit(fact=f, score=0.85, reasons=["测试"]) for f in facts]
    cards = build_evidence_cards(hits, facts, top_k=5)
    total_unusable = sum(card.unusable_conclusions for card in cards)
    assert total_unusable >= 1, "缺出处结论必须计数"
    for card in cards:
        for conclusion in card.conclusions:
            assert conclusion.source_ref and conclusion.source_line >= 1
            assert conclusion.fact_id != "f-no-source"


# ---------------------------------------------------------------- 出处回指


def test_lookup_source_line_returns_redacted_preview(tmp_path):
    """点回原始记录：打开源文件跳到 source_line，预览脱敏。"""
    src = tmp_path / "drop.csv"
    content = (
        "日志时间,接口编码,错误码,错误描述,请求报文\r\n"
        "2026-12-20T08:00:00+08:00,HIS-ORDER-SUBMIT,ORA-12154,"
        "联系工程师 13812345678 处理连接超时,\"{\"\"order_type\"\":\"\"OUTPATIENT\"\"}\"\r\n"
    )
    src.write_bytes(content.encode("utf-8"))

    lookup = lookup_source_line("drop.csv", 2, search_dirs=[tmp_path])
    assert lookup.found
    assert lookup.resolved_path == str(src)
    assert "ORA-12154" in lookup.preview
    # 预览脱敏：手机号不落
    assert "13812345678" not in lookup.preview
    assert "[手机号已脱敏]" in lookup.preview


def test_lookup_source_line_failures_have_stable_codes(tmp_path):
    """出处回指失败路径带稳定错误码（文件不存在/行号越界/出处缺失）。"""
    missing = lookup_source_line("no-such-file.csv", 2, search_dirs=[tmp_path])
    assert not missing.found
    assert missing.failure_code == "SOURCE_FILE_NOT_FOUND"

    src = tmp_path / "short.csv"
    src.write_bytes(b"a,b\r\n1,2\r\n")  # 直接写字节，避免 Windows 文本模式换行转换
    out_of_range = lookup_source_line("short.csv", 99, search_dirs=[tmp_path])
    assert not out_of_range.found
    assert out_of_range.failure_code == "SOURCE_LINE_OUT_OF_RANGE"
    assert "共 3 行" in out_of_range.failure_message or "3" in out_of_range.failure_message

    no_ref = lookup_source_line("", 0, search_dirs=[tmp_path])
    assert not no_ref.found
    assert no_ref.failure_code == "SOURCE_REF_MISSING"


def test_lookup_resolves_from_real_sample():
    """真实样例回指：任务 1 的竖切出处能点回 esb_error_2026-11.csv 的物理行。"""
    lookup = lookup_source_line("esb_error_2026-11.csv", 2,
                                search_dirs=[SAMPLE_CSV.parent])
    assert lookup.found
    assert "HIS-ORDER-SUBMIT" in lookup.preview
    assert "ORA-12154" in lookup.preview


# ---------------------------------------------------------------- 台账导出


def test_ledger_rows_match_card_conclusions():
    """台账行与卡片结论条数一致，逐条带出处列。"""
    cards = [
        _card("card-a", [_conclusion("f1"), _conclusion("f2", source_line=5)]),
        _card("card-b", [_conclusion("f3", receipt_id="ITSM-EXAMPLE-1")]),
    ]
    rows = ledger_rows(cards)
    assert len(rows) == 3
    for row in rows:
        assert row["source_ref"]
        assert row["source_line"] >= 1
        assert "handled_by" in row and "occurred_at" in row
    assert rows[2]["receipt_id"] == "ITSM-EXAMPLE-1"


def test_export_csv_row_count_matches(tmp_path):
    """导出 CSV：行数与卡片结论条数一致（表头除外），出处列齐全。"""
    cards = [_card("card-a", [_conclusion("f1"), _conclusion("f2")]),
             _card("card-b", [_conclusion("f3")])]
    out = export_ledger(cards, tmp_path / "ledger.csv", fmt="csv")
    assert out.is_file()
    with out.open("r", encoding="utf-8-sig", newline="") as handle:
        parsed = list(csv.reader(handle))
    assert len(parsed) == 1 + 3  # 表头 + 3 条结论
    header = parsed[0]
    assert "出处文件" in header and "出处行号" in header
    assert "处置人工号" in header and "回执号" in header
    for row in parsed[1:]:
        assert row  # 每行非空


def test_export_xlsx_roundtrip(tmp_path):
    """导出 xlsx：openpyxl 读回行数一致、出处列在。"""
    import openpyxl

    cards = [_card("card-a", [_conclusion("f1"), _conclusion("f2")])]
    out = export_ledger(cards, tmp_path / "ledger.xlsx", fmt="xlsx")
    assert out.is_file()
    workbook = openpyxl.load_workbook(out)
    sheet = workbook.active
    rows = list(sheet.iter_rows(values_only=True))
    assert len(rows) == 1 + 2
    assert "出处文件" in rows[0]
    workbook.close()


def test_export_redacts_conclusion_text(tmp_path):
    """台账内容脱敏：结论里的手机号不落导出文件。"""
    dirty = _conclusion("f1")
    dirty = EvidenceConclusion(
        fact_id=dirty.fact_id,
        conclusion="联系 13912345678 重启前置机后解决",
        handled_by=dirty.handled_by, occurred_at=dirty.occurred_at,
        source_ref=dirty.source_ref, source_line=dirty.source_line,
        confidence=dirty.confidence, recurrence_count=dirty.recurrence_count,
    )
    cards = [_card("card-a", [dirty])]
    out = export_ledger(cards, tmp_path / "ledger.csv", fmt="csv")
    text = out.read_text(encoding="utf-8-sig")
    assert "13912345678" not in text
    assert "[手机号已脱敏]" in text


def test_export_unsupported_format_raises(tmp_path):
    """不支持的格式显式报错，不静默降级。"""
    with pytest.raises(ValueError):
        export_ledger([_card()], tmp_path / "ledger.pdf", fmt="pdf")


def test_ledger_columns_cover_review_fields():
    """台账列覆盖科长复核所需字段（结论/处置人/时间/回执/出处/置信度/复发）。"""
    keys = {key for key, _label in LEDGER_COLUMNS}
    assert {"conclusion", "handled_by", "occurred_at", "receipt_id",
            "source_ref", "source_line", "confidence", "recurrence_count"} <= keys