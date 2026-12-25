"""任务 29：实体绑定与归属歧义拒绝测试。

断言组对齐 task.json id 29 的 steps：同摘要多接口码不合并、摘要缺失不合并两个
不同事实、错误码相同但摘要不同不合并；另加人工裁定留痕。
"""

from __future__ import annotations

import hashlib
from typing import Any, Dict, List

import pytest

from ifh.engine.entity import (
    EntityBindingError,
    arbitrate_ambiguity,
    bind_entities,
)


def _digest(payload: str) -> str:
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _fact(ref: str, interface: str, digest: str, *, raw: str = "ORA-12154",
          text: str = "连接超时") -> Dict[str, Any]:
    return {
        "fact_ref": ref,
        "interface_code": interface,
        "payload_digest": digest,
        "raw_error_code": raw,
        "error_text": text,
    }


def test_same_digest_multi_interface_not_merged():
    """同一摘要命中多个接口码：拒绝合并、标归属歧义、进待裁定队列。"""
    shared = _digest('{"order_type":"OUTPATIENT"}')
    facts = [
        _fact("f1", "HIS-ORDER-SUBMIT", shared),
        _fact("f2", "LIS-REPORT-QUERY", shared),
        _fact("f3", "HIS-ORDER-SUBMIT", shared),
    ]
    result = bind_entities(facts)
    # 三条都被标歧义（不是只有跨接口的那两条）
    assert all(b.ambiguous for b in result.bindings)
    assert all("多个接口码" in b.ambiguity_reason for b in result.bindings)
    # 待裁定队列按摘要聚合，列出全部涉及接口
    queue = result.pending_queue
    assert len(queue) == 1
    assert queue[0]["digest"] == shared
    assert set(queue[0]["interfaces"]) == {"HIS-ORDER-SUBMIT", "LIS-REPORT-QUERY"}
    assert len(queue[0]["fact_refs"]) == 3
    # 权威实体键保留各自接口码——没有合并
    keys = {b.authoritative_key for b in result.bindings}
    assert len(keys) == 2  # (HIS, shared) 与 (LIS, shared) 两个实体


def test_missing_digest_does_not_merge_different_facts():
    """摘要缺失：按退化键处理并标注，禁止用空摘要把不同事实并成一条。"""
    facts = [
        _fact("f1", "HIS-ORDER-SUBMIT", "", raw="ORA-12154", text="订单提交连接超时"),
        _fact("f2", "HIS-ORDER-SUBMIT", "", raw="ORA-12154", text="另一份报文也超时"),
        _fact("f3", "LIS-REPORT-QUERY", "", raw="", text="报告回传锁等待"),
    ]
    result = bind_entities(facts)
    # 三条都标摘要缺失，且没有一条被标歧义合并（空摘要不参与合并）
    assert all(b.digest_missing for b in result.bindings)
    assert not any(b.ambiguous for b in result.bindings)
    # 退化键按内容区分：不同文案/接口 → 不同退化键
    degraded_keys = {b.degraded_key for b in result.bindings}
    assert len(degraded_keys) == 3
    assert all(b.degraded_key for b in result.bindings)
    # 摘要缺失不进待裁定队列（队列只管多接口歧义）
    assert result.pending_queue == []


def test_same_error_code_different_digest_not_merged():
    """错误码相同但摘要不同：不同实体（错误码只作归簇辅助键，不单独定簇）。"""
    facts = [
        _fact("f1", "HIS-ORDER-SUBMIT", _digest('{"order_type":"OUTPATIENT"}')),
        _fact("f2", "HIS-ORDER-SUBMIT", _digest('{"order_type":"INPATIENT"}')),
        _fact("f3", "HIS-ORDER-SUBMIT", _digest('{"dept_code":"0301"}')),
    ]
    result = bind_entities(facts)
    # 同码不同摘要 → 三个实体，互不合并、不标歧义
    assert not any(b.ambiguous for b in result.bindings)
    keys = {b.authoritative_key for b in result.bindings}
    assert len(keys) == 3
    # 权威键含摘要：同接口同摘要才会并
    assert all(k[0] == "HIS-ORDER-SUBMIT" for k in keys)
    assert len({k[1] for k in keys}) == 3


def test_arbitration_records_human_decision():
    """人工裁定：选定接口码、留痕（只增不改）、歧义解除。"""
    shared = _digest('{"order_type":"OUTPATIENT"}')
    result = bind_entities([
        _fact("f1", "HIS-ORDER-SUBMIT", shared),
        _fact("f2", "LIS-REPORT-QUERY", shared),
    ])
    assert len(result.pending_queue) == 1

    record = arbitrate_ambiguity(
        result, fact_ref="f2", chosen_interface="LIS-REPORT-QUERY",
        arbitrator="E2002", reason="报文模板核对后归属 LIS", at="2026-12-16T09:00:00+08:00",
    )
    assert record.chosen_interface == "LIS-REPORT-QUERY"
    assert record.arbitrator == "E2002"
    assert len(result.arbitrations) == 1
    # f2 的歧义解除（裁定后不再出现在待裁定队列），f1 仍待裁定
    assert result.binding_of("f2").resolved_interface == "LIS-REPORT-QUERY"
    assert [q["fact_refs"] for q in result.pending_queue] == [["f1"]]
    # 原绑定关系保留可追溯：interface_code 仍是采集时的值
    assert result.binding_of("f2").interface_code == "LIS-REPORT-QUERY"
    assert result.binding_of("f1").ambiguous is True


def test_arbitration_guards():
    """裁定护栏：非歧义绑定不能裁、工号校验、接口码必填。"""
    result = bind_entities([_fact("f1", "HIS-ORDER-SUBMIT", _digest('{"a":1}'))])
    with pytest.raises(EntityBindingError):
        arbitrate_ambiguity(result, fact_ref="f1", chosen_interface="LIS", arbitrator="E1")
    shared = _digest('{"order_type":"OUTPATIENT"}')
    result2 = bind_entities([
        _fact("f1", "HIS-ORDER-SUBMIT", shared),
        _fact("f2", "LIS-REPORT-QUERY", shared),
    ])
    with pytest.raises(EntityBindingError):
        arbitrate_ambiguity(result2, fact_ref="f2", chosen_interface="LIS", arbitrator="张三")
    with pytest.raises(EntityBindingError):
        arbitrate_ambiguity(result2, fact_ref="f2", chosen_interface="", arbitrator="E2002")


def test_entity_binding_summary_counts():
    """绑定结果摘要计数可观测（歧义/摘要缺失/已裁定分列）。"""
    shared = _digest('{"order_type":"OUTPATIENT"}')
    result = bind_entities([
        _fact("f1", "HIS-ORDER-SUBMIT", shared),
        _fact("f2", "LIS-REPORT-QUERY", shared),
        _fact("f3", "EMR-DOC-SUBMIT", "", raw="", text="缺摘要事实"),
    ])
    summary = result.summary()
    assert summary["total"] == 3
    assert summary["ambiguous"] == 2
    assert summary["digest_missing"] == 1
    assert summary["arbitrated"] == 0