"""任务 19：人工补录 adapter 测试。

断言组对齐 task.json id 19 的 steps：出处缺失的补录不出现在依据卡结果中、
脱敏后正文不含原手机号、来源过滤可用；另加处置人工号校验与同表共存。
"""

from __future__ import annotations

from typing import List

import pytest

from ifh.adapters.file_drop import FileDropAdapter
from ifh.adapters.manual import (
    SOURCE_TYPES,
    ManualAdapter,
    ManualRecord,
)
from ifh.engine.evidence import build_evidence_cards
from ifh.engine.retrieve import search_facts
from ifh.models import FaultFact
from ifh.redaction import is_valid_staff_id, redact_text, scan_text

PROJECT_ROOT = __import__("pathlib").Path(__file__).resolve().parent.parent


def _auto_fact() -> FaultFact:
    """一条自动采集的事实（出处真实行号），与补录事实写同一张表。"""
    return FaultFact(
        fact_id="fact-auto-0001",
        event_time="2026-12-01T08:00:01+08:00",
        ingest_time="2026-12-01T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="调用订单提交接口时数据库连接超时",
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop_normal_8rows.csv",
        source_line=2,
        batch_date="2026-12-01",
        source_kind="file_drop",
        summary="上次补了中间件到 HIS 的网络白名单后解决",
        handled_by="E1001",
    )


def test_source_missing_record_not_in_evidence_card_but_searchable():
    """出处缺失的补录：不进依据卡，但内部检索可见（card_eligible=False）。"""
    records = [
        ManualRecord(
            conclusion="核对 ESB 与 HIS 之间防火墙策略后恢复，工单已闭环",
            source_type="工单号",
            source_id="TK-20261201-007",
            handled_by="E2002",
            occurred_at="2026-12-01T10:00:00+08:00",
            interface_code="HIS-ORDER-SUBMIT",
        ),
        ManualRecord(
            conclusion="让厂商重启了前置机服务后恢复",  # 出处缺失
            source_type="",
            source_id="",
            handled_by="E2003",
            occurred_at="2026-12-01T11:00:00+08:00",
            interface_code="HIS-ORDER-SUBMIT",
        ),
    ]
    adapter = ManualAdapter(records)
    facts, failures = adapter.collect_facts()
    assert len(facts) == 2
    with_source, without_source = facts
    assert with_source.card_eligible is True
    assert with_source.source_ref == "工单号:TK-20261201-007"
    assert without_source.card_eligible is False
    assert without_source.source_ref == ""
    # 出处缺失进失败清单（可观测），但不拒收
    assert any(f.error_code == "MANUAL_SOURCE_MISSING" for f in failures)

    all_facts: List[FaultFact] = [_auto_fact(), *facts]
    # 内部检索：两条补录都可见（不按 card_eligible 过滤）
    internal = search_facts(all_facts, interface_code="HIS-ORDER-SUBMIT",
                            source_kind="manual", threshold=0.0, top_k=10)
    assert len(internal) == 2
    # 出卡口径：只看可出卡事实
    card_only = search_facts(all_facts, interface_code="HIS-ORDER-SUBMIT",
                             card_eligible=True, threshold=0.0, top_k=10)
    card_fact_ids = {h.fact.fact_id for h in card_only}
    assert without_source.fact_id not in card_fact_ids
    assert with_source.fact_id in card_fact_ids

    # 依据卡：把未过滤的命中交给组装层，出处缺失的结论仍须被剔除并计数（R1 双保险）
    cards = build_evidence_cards(internal, all_facts, top_k=5)
    conclusion_fact_ids = {c.fact_id for card in cards for c in card.conclusions}
    assert without_source.fact_id not in conclusion_fact_ids
    manual_card = [card for card in cards if card.interface_code == "HIS-ORDER-SUBMIT"
                   and card.normalized_error_code == ""]
    assert manual_card, "补录事实应成卡（独立归簇键）"
    assert len(manual_card[0].conclusions) == 1, "有出处的补录结论应展示，缺出处的剔除"
    assert manual_card[0].unusable_conclusions == 1, "剔除要计数，不悄悄少给"


def test_redaction_before_storage():
    """结论正文入库前统一过脱敏：手机号 / 身份证 / 银行卡 / 住院号都不落原值。"""
    dirty = (
        "工程师现场联系 13812345678 处理，患者身份证 110101199003074512，"
        "银行卡 6222021234567890123，住院号:ZY1234567，处理后恢复"
    )
    adapter = ManualAdapter([ManualRecord(
        conclusion=dirty, source_type="厂商邮件", source_id="MAIL-2026-88",
        handled_by="E3003", occurred_at="2026-12-02T09:00:00+08:00",
        interface_code="LIS-REPORT-QUERY",
    )])
    facts, failures = adapter.collect_facts()
    assert not failures
    stored = facts[0].summary
    assert "13812345678" not in stored
    assert "110101199003074512" not in stored
    assert "6222021234567890123" not in stored
    assert "ZY1234567" not in stored
    assert "[手机号已脱敏]" in stored
    assert "[身份证已脱敏]" in stored
    assert scan_text(stored) == []  # 脱敏后回查无命中
    # error_text 同样已脱敏（依据卡回指也不露原值）
    assert "13812345678" not in facts[0].error_text


def test_redaction_rules_cover_all_identifiers():
    """脱敏规则逐类命中（身份证 / 住院号 / 手机号 / 银行卡）。"""
    text = "张*三 手机 13900001111 身份证 11010519491231002X 银行卡 6228480012345678901 门诊号:MZ00998877"
    redacted = redact_text(text)
    assert "13900001111" not in redacted
    assert "11010519491231002X" not in redacted
    assert "6228480012345678901" not in redacted
    assert "MZ00998877" not in redacted
    findings = {f.label for f in scan_text(text)}
    assert {"身份证", "手机号", "银行卡", "门诊号"} <= findings


def test_source_filter_usable():
    """来源过滤可用：补录与自动采集同表，按 source_kind 区分。"""
    records = [ManualRecord(
        conclusion="补字典字段后解决", source_type="群消息编号", source_id="MSG-778",
        handled_by="E4004", interface_code="HIS-ORDER-SUBMIT",
    )]
    facts, _ = ManualAdapter(records).collect_facts()
    drop_file = PROJECT_ROOT / "tests" / "samples" / "drop_normal_8rows.csv"
    drop_result = FileDropAdapter(drop_file).collect_detail()
    from dataclasses import replace

    auto_facts = [
        replace(
            FaultFact.from_event(f"fact-drop-{i}", event, summary=event.error_text),
            handled_by="E1001",
        )
        for i, event in enumerate(drop_result.events)
    ]
    all_facts = [*auto_facts, *facts]
    manual_only = search_facts(all_facts, source_kind="manual", threshold=0.0, top_k=50)
    file_only = search_facts(all_facts, source_kind="file_drop", threshold=0.0, top_k=50)
    assert len(manual_only) == 1
    assert manual_only[0].fact.summary == "补字典字段后解决"
    assert len(file_only) == 8
    assert all(h.fact.source_kind == "file_drop" for h in file_only)


def test_handled_by_must_be_staff_id_not_name():
    """处置人只落工号占位不落姓名：含中文拒收并进失败清单。"""
    assert is_valid_staff_id("E2002") is True
    assert is_valid_staff_id("ops-01") is True
    assert is_valid_staff_id("张三") is False
    assert is_valid_staff_id("") is False

    records = [
        ManualRecord(conclusion="结论 A", source_type="工单号", source_id="TK-1",
                     handled_by="李四"),  # 姓名 → 拒收
        ManualRecord(conclusion="结论 B", source_type="工单号", source_id="TK-2",
                     handled_by="E5005"),  # 工号 → 入库
    ]
    facts, failures = ManualAdapter(records).collect_facts()
    assert len(facts) == 1
    assert facts[0].handled_by == "E5005"
    assert any(f.error_code == "MANUAL_HANDLED_BY_INVALID" for f in failures)
    # 姓名原值不落失败清单（审计/日志纪律）
    assert "李四" not in str([f.message for f in failures])


def test_empty_conclusion_rejected():
    """缺处置结论正文：不入库，进失败清单。"""
    records = [ManualRecord(conclusion="   ", source_type="工单号", source_id="TK-9",
                            handled_by="E6006")]
    facts, failures = ManualAdapter(records).collect_facts()
    assert facts == []
    assert failures[0].error_code == "MANUAL_CONCLUSION_EMPTY"


def test_source_types_fixed_enum():
    """出处类型固定三选一。"""
    assert SOURCE_TYPES == ("工单号", "群消息编号", "厂商邮件")
    records = [ManualRecord(conclusion="x", source_type="朋友圈", source_id="1",
                            handled_by="E7007")]
    facts, failures = ManualAdapter(records).collect_facts()
    # 非枚举出处 → 视同出处缺失：可入库但不可出卡
    assert facts[0].card_eligible is False
    assert any(f.error_code == "MANUAL_SOURCE_MISSING" for f in failures)