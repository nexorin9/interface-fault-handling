"""任务 37：实体链接写时 + 实体加权读时测试。

断言组对齐 task.json id 37 的 steps：同实体加权生效、超过上限被截断、
低于阈值的实体不参与加权；另加写时链接落库口径与可解释理由。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ifh.engine.cluster import THRESHOLD_REGISTRY
from ifh.engine.entity_link import (
    ENTITY_BOOST_CAP,
    ENTITY_MIN_WEIGHT,
    ENTITY_WEIGHTS,
    EntityLink,
    boost_facts,
    entity_boost,
    fact_entity_columns,
    link_fact_entities,
    link_facts,
)
from ifh.models import FaultFact
from ifh.storage.store import EvidenceStore


def _fact(fact_id: str = "f1", **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-22T08:00:00+08:00",
        ingest_time="2026-12-22T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="数据库连接超时",
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type,dept_code",
        source_ref="drop.csv",
        source_line=2,
        batch_date="2026-12-22",
        source_kind="file_drop",
        summary="连接超时",
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


# ---------------------------------------------------------------- 写时链接


def test_write_time_linking_extracts_entity_columns():
    """写时链接：interface_code / caller_system / payload_shape / batch_date 抽成实体。"""
    link = link_fact_entities(_fact().to_dict())
    assert link.fact_ref == "f1"
    assert link.entities["interface_code"] == "HIS-ORDER-SUBMIT"
    assert link.entities["caller_system"] == "HIS"
    assert link.entities["payload_shape"] == "order_type,dept_code"
    assert link.entities["batch_date"] == "2026-12-22"


def test_write_time_linking_skips_empty_values():
    """空值不进实体库（缺调用方的事实不挂空调用方实体）。"""
    link = link_fact_entities(_fact(caller_system="", payload_shape="").to_dict())
    assert "caller_system" not in link.entities
    assert "payload_shape" not in link.entities
    assert "interface_code" in link.entities


def test_entity_columns_persisted_in_fact_table(tmp_path: Path):
    """实体列随事实落库：读回后实体链接口径一致。"""
    store = EvidenceStore(tmp_path / "evidence.db")
    store.migrate()
    fact = _fact()
    store.insert_fact(fact)
    loaded = store.get_fact("f1")
    columns = fact_entity_columns(loaded)
    assert columns["interface_code"] == "HIS-ORDER-SUBMIT"
    assert columns["caller_system"] == "HIS"
    assert columns["payload_shape"] == "order_type,dept_code"
    store.close()


def test_batch_linking():
    """批量写时链接保持输入顺序。"""
    facts = [_fact("a").to_dict(), _fact("b", interface_code="LIS-REPORT-QUERY").to_dict()]
    links = link_facts(facts)
    assert [link.fact_ref for link in links] == ["a", "b"]
    assert links[1].entities["interface_code"] == "LIS-REPORT-QUERY"


# ---------------------------------------------------------------- 读时加权


def test_same_entity_boost_applies():
    """同实体加权生效：接口码命中给 0.5，调用方命中再给 0.3（触顶截断到 0.5）。"""
    query = {"interface_code": "HIS-ORDER-SUBMIT"}
    candidate = link_fact_entities(_fact().to_dict())
    result = entity_boost(query, candidate)
    assert result.boost == pytest.approx(0.5)
    assert any("interface_code 命中" in r for r in result.reasons)

    # 调用方命中但接口码不命中 → 0.3
    result2 = entity_boost({"caller_system": "HIS"}, candidate)
    assert result2.boost == pytest.approx(0.3)


def test_boost_cap_truncates():
    """加权上限 0.5：三实体全命中也不超过上限（照源产品纪律）。"""
    query = {
        "interface_code": "HIS-ORDER-SUBMIT",
        "caller_system": "HIS",
        "payload_shape": "order_type,dept_code",
    }
    candidate = link_fact_entities(_fact().to_dict())
    result = entity_boost(query, candidate)
    assert result.boost == pytest.approx(ENTITY_BOOST_CAP)
    assert result.boost <= 0.5
    assert any("截断" in r for r in result.reasons), "触顶要留痕"


def test_weak_entity_below_threshold_not_weighted():
    """实体库阈值：batch_date 权重 0.05 < 0.1，命中也不参与加权。"""
    assert ENTITY_WEIGHTS["batch_date"] < ENTITY_MIN_WEIGHT
    query = {"batch_date": "2026-12-22"}
    candidate = link_fact_entities(_fact().to_dict())
    result = entity_boost(query, candidate)
    assert result.boost == 0.0
    assert "batch_date" in result.skipped_weak, "弱实体命中要记入跳过清单（可解释）"

    # 弱实体 + 强实体混合：只算强实体
    query2 = {"batch_date": "2026-12-22", "interface_code": "HIS-ORDER-SUBMIT"}
    result2 = entity_boost(query2, candidate)
    assert result2.boost == pytest.approx(0.5)
    assert "batch_date" in result2.skipped_weak


def test_mismatched_entities_no_boost():
    """实体取值不同 → 不加权。"""
    query = {"interface_code": "LIS-REPORT-QUERY"}
    candidate = link_fact_entities(_fact().to_dict())
    result = entity_boost(query, candidate)
    assert result.boost == 0.0
    assert result.reasons == []


def test_empty_query_no_boost():
    """空查询实体 → 0 加权，不抛错。"""
    candidate = link_fact_entities(_fact().to_dict())
    assert entity_boost({}, candidate).boost == 0.0
    assert entity_boost({"interface_code": ""}, candidate).boost == 0.0


def test_boost_facts_preserves_order_and_scores():
    """批量读时加权：保持输入顺序，同接口事实得高分、异接口得 0。"""
    facts = [
        _fact("same-iface").to_dict(),
        _fact("diff-iface", interface_code="LIS-REPORT-QUERY",
              caller_system="LIS", payload_shape="report_type").to_dict(),
    ]
    results = boost_facts({"interface_code": "HIS-ORDER-SUBMIT"}, facts)
    assert [ref for ref, _ in results] == ["same-iface", "diff-iface"]
    assert results[0][1].boost == pytest.approx(0.5)
    assert results[1][1].boost == 0.0


def test_custom_weights_injectable():
    """权重表可注入（调参与测试用），缺省走模块常量。"""
    candidate = EntityLink(fact_ref="x", entities={"interface_code": "A"})
    result = entity_boost({"interface_code": "A"}, candidate,
                          weights={"interface_code": 0.9}, cap=0.5)
    assert result.boost == pytest.approx(0.5)  # 0.9 触顶截断到 0.5


def test_weighting_registered_in_threshold_registry():
    """实体加权权重/阈值/上限登记阈值登记表（改动留痕）。"""
    entry = next((e for e in THRESHOLD_REGISTRY if e.key == "entity.weighting"), None)
    assert entry is not None
    assert "cap=0.5" in entry.value
    assert "min_weight=0.1" in entry.value
    assert entry.effective_date and entry.basis and entry.reason
    assert ENTITY_BOOST_CAP == 0.5
    assert ENTITY_MIN_WEIGHT == 0.1