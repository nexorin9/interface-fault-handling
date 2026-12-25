"""端到端竖切自检：真实形态错误流水 → 带出处的故障事实 → 处置依据卡。

覆盖任务 1 的验收口径：脏行不丢、乱码行计入失败、每条事实带出处行号、
依据卡每条结论可点回原始记录行。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ifh.adapters.file_drop import AdapterError, read_drop_file
from ifh.cli import collect, search
from ifh.engine.normalize import normalize_error_code, payload_digest

SAMPLE = Path(__file__).resolve().parent / "samples" / "esb_error_2026-11.csv"


@pytest.fixture()
def dropped():
    return read_drop_file(SAMPLE)


def test_collect_produces_facts_with_source_line(dropped):
    assert dropped.events, "样例应至少读出一条故障事实"
    for event in dropped.events:
        assert event.interface_code
        assert event.normalized_error_code
        assert event.payload_digest
        assert event.source_ref.endswith(".csv")
        assert event.source_line >= 2, "行号按物理行记，表头占第 1 行"


def test_source_line_points_at_real_line(dropped):
    """出处行号必须与源文件物理行一致（依据卡要能点回原始记录）。"""
    physical = SAMPLE.read_bytes().replace(b"\r\n", b"\n").split(b"\n")
    for event in dropped.events:
        line = physical[event.source_line - 1]
        assert event.interface_code.encode("utf-8") in line


def test_mojibake_row_counted_not_dropped(dropped):
    """乱码行标不可解析并计入失败计数，不静默丢弃。"""
    codes = {f.error_code for f in dropped.failures}
    assert "ROW_UNDECODABLE" in codes
    assert dropped.failure_count >= 1


def test_missing_column_row_reports_column_count(dropped):
    """缺列行显式报列数，不补默认值。"""
    missing = [f for f in dropped.failures if f.error_code == "ROW_FIELD_MISSING"]
    assert missing, "样例应含一行缺列"
    assert "7 列" in missing[0].message


def test_gb18030_row_decoded_by_fallback(dropped):
    """GB18030 混编行能被兜底解出，不整批报废。"""
    texts = [e.error_text for e in dropped.events]
    assert any("龘" in t for t in texts)


def test_duplicate_event_deduplicated(dropped):
    """同一事件重复投递按（报文摘要 + 事件时间）去重；不同时间的复发各留一条。"""
    assert dropped.duplicate_rows == 1
    timeouts = [e for e in dropped.events if e.normalized_error_code == "CONN_TIMEOUT"]
    assert len(timeouts) == 3, "三次不同时间出现的同错必须都留下"


def test_missing_header_column_raises(tmp_path):
    """表头缺必填列要硬失败并写明理由。"""
    bad = tmp_path / "bad.csv"
    bad.write_text("时间,备注\n2026-11-20T10:00:00+08:00,少列\n", encoding="utf-8")
    with pytest.raises(AdapterError) as excinfo:
        read_drop_file(bad)
    assert excinfo.value.error_code == "COLUMN_MISSING"
    assert "interface_code" in excinfo.value.message


def test_digest_is_stable_and_shape_has_no_values(dropped):
    """摘要稳定；报文形状只留字段名，不留取值。"""
    payload = '{"order_type":"OUTPATIENT","dept_code":"0301"}'
    assert payload_digest(payload) == payload_digest(payload)
    assert len(payload_digest(payload)) == 16
    for event in dropped.events:
        assert "OUTPATIENT" not in event.payload_shape
        assert "0301" not in event.payload_shape


def test_normalize_keeps_raw_code_and_flags_unknown():
    """标准化不覆盖原始码；未知厂商码保留原值。"""
    result = normalize_error_code("ORA-99999", "厂商私有码")
    assert result.normalized_error_code == "ORA-99999"
    assert result.status == "未知厂商码"
    exact = normalize_error_code("ORA-12154", "连接超时")
    assert exact.normalized_error_code == "CONN_TIMEOUT"
    assert exact.status == "精确命中"


def test_cli_collect_then_search_writes_artifacts(tmp_path):
    """一条竖切：collect 落事实，search 落依据卡，每条结论带出处行号。"""
    out = tmp_path / "out"
    collected = collect(str(SAMPLE), str(out))
    assert collected["summary"]["collected"] >= 5
    assert collected["summary"]["failures"] >= 1

    searched = search(
        collected["facts"],
        str(out),
        interface_code="HIS-ORDER-SUBMIT",
        top_k=5,
    )
    payload = searched["summary"]
    assert payload["hit_count"] > 0
    assert payload["cards"]
    card = payload["cards"][0]
    assert card["recurrence_count"] >= 2, "同一接口同一错应识别为复发"
    for conclusion in card["conclusions"]:
        assert conclusion["source_ref"]
        assert conclusion["source_line"] >= 2

    on_disk = json.loads((out / "evidence_cards.json").read_text(encoding="utf-8"))
    assert on_disk["hit_count"] == payload["hit_count"]


def test_no_precedent_reports_first_time(tmp_path):
    """无历史先例时显示「首次出现 · 无先例」，不套用旧结论（R2）。"""
    out = tmp_path / "out"
    collected = collect(str(SAMPLE), str(out))
    searched = search(collected["facts"], str(out), interface_code="NOT-EXIST-CODE")
    payload = searched["summary"]
    assert payload["no_precedent"] is True
    assert payload["no_precedent_note"]["summary"] == "首次出现 · 无先例"
    assert payload["cards"] == []
