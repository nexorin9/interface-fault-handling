"""任务 26：人工推翻与改判的交互契约测试。

断言组对齐 task.json id 26 的 steps：推翻不删除原事实、改判后两簇归属都可追溯、
理由类别枚举齐全、推翻必须带理由、处置人只落工号。
"""

from __future__ import annotations

import pytest

from ifh.engine.override import (
    REASON_CATEGORIES,
    ClusterLedger,
    OverrideError,
    override_cluster,
    override_stats,
    reassign_fact,
    validate_override_inputs,
)

FIXED_AT = "2026-12-11T09:00:00+08:00"


def _ledger_with_fact(fact_id: str = "fact-0001", cluster_id: str = "lex-resource_wait-0") -> ClusterLedger:
    ledger = ClusterLedger()
    ledger.assign_initial(fact_id, cluster_id, at=FIXED_AT)
    return ledger


def test_reason_categories_enum_complete():
    """理由类别为固定枚举四类（错误归并/错误拆分/无关/根因描述不准）。"""
    assert REASON_CATEGORIES == ("错误归并", "错误拆分", "无关", "根因描述不准")


def test_override_without_reason_rejected():
    """推翻必须带理由：自由文本为空或类别非法一律拒。"""
    ledger = _ledger_with_fact()
    with pytest.raises(OverrideError):
        override_cluster(
            ledger, fact_ids=["fact-0001"], original_cluster_id="lex-x",
            reason_category="错误归并", reason_text="   ", overridden_by="E1001", at=FIXED_AT,
        )
    with pytest.raises(OverrideError):
        override_cluster(
            ledger, fact_ids=["fact-0001"], original_cluster_id="lex-x",
            reason_category="随便写的类别", reason_text="理由", overridden_by="E1001", at=FIXED_AT,
        )
    # 拒收后归属账不受影响（失败不静默改数据）
    assert ledger.current_cluster_of("fact-0001") == "lex-resource_wait-0"
    assert ledger.all_overrides() == []


def test_override_keeps_fact_and_records_reason():
    """推翻不删除原事实：事实层不动，推翻记录与归属历史可追溯。"""
    ledger = _ledger_with_fact()
    record = override_cluster(
        ledger,
        fact_ids=["fact-0001"],
        original_cluster_id="lex-resource_wait-0",
        reason_category="错误归并",
        reason_text="这条是锁等待被并进连接超时簇了，根因不同",
        overridden_by="E1001",
        at=FIXED_AT,
    )
    assert record.kind == "推翻"
    assert record.reason_category == "错误归并"
    assert record.overridden_by == "E1001"
    # 推翻记录在账
    assert ledger.all_overrides() == [record]
    # 原簇归属记录保留 + 推翻追加的归属记录（历史可追溯当初凭什么被认下来）
    history = ledger.history_of("fact-0001")
    assert len(history) == 2
    assert history[0].source == "initial" and history[0].cluster_id == "lex-resource_wait-0"
    assert history[1].source == "override" and history[1].override_id == record.override_id
    # 事实本身仍在（归属指向未变，推翻不是删除）
    assert ledger.current_cluster_of("fact-0001") == "lex-resource_wait-0"


def test_reassign_keeps_both_cluster_attributions():
    """改判后两簇归属都可追溯：原簇记录保留，新簇记录追加，事实不删除。"""
    ledger = _ledger_with_fact("fact-0002", "lex-resource_wait-1")
    record = reassign_fact(
        ledger,
        fact_id="fact-0002",
        target_cluster_id="lex-auth-0",
        reason_category="错误归并",
        reason_text="认证失败不该在资源等待簇",
        overridden_by="E1002",
        at=FIXED_AT,
    )
    assert record.kind == "改判"
    assert record.original_cluster_id == "lex-resource_wait-1"
    assert record.target_cluster_id == "lex-auth-0"

    history = ledger.history_of("fact-0002")
    # 原簇归属保留 + 新簇归属追加
    clusters_in_history = [entry.cluster_id for entry in history]
    assert "lex-resource_wait-1" in clusters_in_history
    assert "lex-auth-0" in clusters_in_history
    assert history[0].source == "initial"
    assert history[-1].source == "reassign" and history[-1].override_id == record.override_id
    assert ledger.current_cluster_of("fact-0002") == "lex-auth-0"


def test_reassign_guards():
    """改判护栏：同簇不构成改判、无归属历史不能改判、目标簇必填。"""
    ledger = _ledger_with_fact("fact-0003", "lex-a")
    with pytest.raises(OverrideError):
        reassign_fact(ledger, fact_id="fact-0003", target_cluster_id="lex-a",
                      reason_category="无关", reason_text="理由", overridden_by="E1003")
    with pytest.raises(OverrideError):
        reassign_fact(ledger, fact_id="fact-不存在", target_cluster_id="lex-b",
                      reason_category="无关", reason_text="理由", overridden_by="E1003")
    with pytest.raises(OverrideError):
        reassign_fact(ledger, fact_id="fact-0003", target_cluster_id="",
                      reason_category="无关", reason_text="理由", overridden_by="E1003")


def test_handler_must_be_staff_id_and_name_not_recorded():
    """处置人只落工号占位不落姓名：含中文拒收，原值不进推翻记录。"""
    ledger = _ledger_with_fact()
    with pytest.raises(OverrideError) as exc_info:
        override_cluster(
            ledger, fact_ids=["fact-0001"], original_cluster_id="lex-x",
            reason_category="无关", reason_text="误报", overridden_by="张三", at=FIXED_AT,
        )
    assert "张三" not in str(exc_info.value)
    assert ledger.all_overrides() == []

    # 合法工号通过；理由文本过脱敏（手机号不落记录）
    record = override_cluster(
        ledger, fact_ids=["fact-0001"], original_cluster_id="lex-x",
        reason_category="根因描述不准",
        reason_text="联系 13812345678 核实后改判", overridden_by="E2001", at=FIXED_AT,
    )
    assert record.overridden_by == "E2001"
    assert "13812345678" not in record.reason_text
    assert "[手机号已脱敏]" in record.reason_text
    # 现场原话的非标识部分保留
    assert "核实后改判" in record.reason_text


def test_override_stats_by_category():
    """理由类别枚举用于统计（金标准归类口径）。"""
    ledger = ClusterLedger()
    ledger.assign_initial("f1", "c1")
    ledger.assign_initial("f2", "c2")
    override_cluster(ledger, fact_ids=["f1"], original_cluster_id="c1",
                     reason_category="错误归并", reason_text="r1", overridden_by="E1", at=FIXED_AT)
    reassign_fact(ledger, fact_id="f2", target_cluster_id="c3",
                  reason_category="错误拆分", reason_text="r2", overridden_by="E1", at=FIXED_AT)
    override_cluster(ledger, fact_ids=["f1"], original_cluster_id="c1",
                     reason_category="错误归并", reason_text="r3", overridden_by="E2", at=FIXED_AT)
    stats = override_stats(ledger.all_overrides())
    assert stats["错误归并"] == 2
    assert stats["错误拆分"] == 1
    assert stats["无关"] == 0
    assert stats["根因描述不准"] == 0