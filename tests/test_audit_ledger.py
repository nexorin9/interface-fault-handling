"""任务 13：操作账与检索审计测试。

断言组对齐 task.json id 13 的 steps：一次检索落一条检索审计并可按 fact_id
反查命中、操作账记录失败动作；另加审计表只增不改触发器纪律自检。
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import List

import pytest

from ifh.audit.ledger import AUDIT_ACTIONS, AuditLedger, Citation
from ifh.storage.store import EvidenceStore

AT = "2027-01-01T09:00:00+08:00"


@dataclass
class FakeHit:
    """检索命中替身（带 fact_id/score/context_chars，与检索层口径一致）。"""

    fact_id: str
    score: float
    context_chars: int = 12
    rank: int = 0


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


@pytest.fixture()
def ledger(store) -> AuditLedger:
    return AuditLedger(store)


# ---------------------------------------------------------------- 检索审计


def test_one_search_logs_one_retrieval_audit(ledger, store):
    """一次检索落一条检索审计：fact_id/rank/score/context_chars/查询条件/引用人。"""
    hits = [FakeHit("fact-a", 0.85), FakeHit("fact-b", 0.62)]
    query = {"interface_code": "HIS-ORDER-SUBMIT", "keyword": "连接超时",
             "normalized_error_code": "CONN_TIMEOUT", "batch_date": ""}
    logged = ledger.record_search_audit(hits, query, queried_by="E1001")
    assert logged == 2

    # 按 fact_id 反查命中
    citations = ledger.who_cited("fact-a")
    assert len(citations) == 1
    cite = citations[0]
    assert isinstance(cite, Citation)
    assert cite.fact_id == "fact-a"
    assert cite.queried_by == "E1001"
    assert cite.score == 0.85
    assert cite.query_interface == "HIS-ORDER-SUBMIT"
    assert cite.query_keyword == "连接超时"
    assert cite.queried_at  # 引用时间落账

    # 第二条命中独立落账
    assert len(ledger.who_cited("fact-b")) == 1


def test_retrieval_audit_query_condition_summary(ledger):
    """检索审计记查询条件摘要（四过滤面），可复核「当时怎么查的」。"""
    ledger.log_retrieval(
        fact_id="fact-x",
        query={"interface_code": "LIS-REPORT-QUERY", "normalized_error_code": "FIELD_MISSING",
               "keyword": "缺字段", "batch_date": "2026-12-28"},
        rank=1, score=0.91, context_chars=30, queried_by="E2002",
    )
    cite = ledger.who_cited("fact-x")[0]
    assert cite.query_interface == "LIS-REPORT-QUERY"
    assert cite.query_error_code == "FIELD_MISSING"
    assert cite.query_batch == "2026-12-28"
    assert cite.queried_by == "E2002"


def test_who_cited_empty_for_unknown_fact(ledger):
    """无引用的先例反查为空列表（不报错）。"""
    assert ledger.who_cited("fact-nonexistent") == []


# ---------------------------------------------------------------- 操作账


def test_operation_ledger_records_failed_action(ledger):
    """操作账记录失败动作：错误码/操作人/时间齐备，可复核。"""
    op_id = ledger.log_operation(
        action="writeback", object_type="cluster", object_id="cand-001",
        result="失败", error_code="ITSM_TIMEOUT", operator="E1001",
        detail="ITSM 写回超时", duration_ms=30000, attempts=3,
    )
    assert op_id

    failed = ledger.failed_operations(object_id="cand-001")
    assert len(failed) == 1
    op = failed[0]
    assert op["action"] == "writeback"
    assert op["result"] == "失败"
    assert op["error_code"] == "ITSM_TIMEOUT"
    assert op["operator"] == "E1001"
    assert op["attempts"] == 3
    assert op["created_at"]


def test_operation_ledger_records_success_and_filters(ledger):
    """操作账成功动作也落账，可按动作/结果过滤。"""
    ledger.log_operation(action="collect", object_type="batch", object_id="b-1",
                         result="成功", operator="system")
    ledger.log_operation(action="merge", object_type="cluster", object_id="c-1",
                         result="成功")
    ledger.log_operation(action="writeback", object_type="cluster", object_id="c-1",
                         result="失败", error_code="ITSM_422")

    assert len(ledger.operations(action="collect")) == 1
    assert len(ledger.operations(result="失败")) == 1
    assert len(ledger.operations(object_id="c-1")) == 2


def test_operation_action_must_be_six_kinds(ledger):
    """审计动作限定六类（采集/抽取/归并/检索/写回/模型），越界拒绝。"""
    assert set(AUDIT_ACTIONS) == {"collect", "extract", "merge", "retrieval", "writeback", "model"}
    with pytest.raises(ValueError):
        ledger.log_operation(action="dance", object_type="x", object_id="y", result="成功")


def test_audit_trail_combines_citations_and_operations(ledger):
    """合并视图：一条事实的引用记录 + 相关操作账。"""
    ledger.log_retrieval(fact_id="fact-t", query={"keyword": "k"}, rank=1,
                         score=0.5, queried_by="E1")
    ledger.log_operation(action="writeback", object_type="fact", object_id="fact-t",
                         result="成功", operator="E1")
    trail = ledger.audit_trail("fact-t")
    assert trail["fact_id"] == "fact-t"
    assert len(trail["citations"]) == 1
    assert len(trail["operations"]) == 1


# ---------------------------------------------------------------- 只增不改纪律


def test_audit_tables_are_append_only(ledger, store):
    """审计表只增不改：retrievals/writeback_ops 的 UPDATE/DELETE 被触发器拒绝。"""
    ledger.log_retrieval(fact_id="fact-ao", query={"keyword": "k"}, rank=1, score=0.5)
    ledger.log_operation(action="collect", object_type="batch", object_id="b-ao", result="成功")

    connection = store.connect()
    # UPDATE 被拒
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)) as exc_info:
        connection.execute("UPDATE retrievals SET queried_by = 'hacked' WHERE fact_id = 'fact-ao'")
        assert "APPEND_ONLY_VIOLATION" in str(exc_info.value)
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        connection.execute("UPDATE writeback_ops SET result = '成功' WHERE object_id = 'b-ao'")
    # DELETE 被拒
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        connection.execute("DELETE FROM retrievals WHERE fact_id = 'fact-ao'")
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        connection.execute("DELETE FROM writeback_ops WHERE object_id = 'b-ao'")
    # 原记录未被篡改（只增不改）
    assert ledger.who_cited("fact-ao")[0].queried_by == ""


def test_verify_append_only_self_check(ledger):
    """只增不改自检：verify_append_only 报四个触发器均在（无缺失）。"""
    ledger.log_retrieval(fact_id="fact-vo", query={}, rank=1, score=0.1)
    ledger.log_operation(action="extract", object_type="fact", object_id="fact-vo", result="成功")
    result = ledger.verify_append_only()
    for trigger in ("trg_retrievals_no_update", "trg_retrievals_no_delete",
                    "trg_writeback_ops_no_update", "trg_writeback_ops_no_delete"):
        assert result[trigger] == "在", f"{trigger} 应存在：{result}"
        assert "缺失" not in result[trigger]
