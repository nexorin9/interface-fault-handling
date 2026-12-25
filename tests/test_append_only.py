"""任务 33：只增不改触发器 + FTS5 虚表与索引重建测试。

断言组对齐 task.json id 33 的 steps：越权 UPDATE/DELETE 被拒并落审计；
更正以新事实追加 + 指向被更正事实；FTS5 同步触发器维护索引；
索引重建后检索结果集逐条相等。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import List

import pytest

from ifh.models import FaultFact
from ifh.storage.store import SCHEMA_VERSION, EvidenceStore


def _fact(fact_id: str, text: str = "调用订单提交接口时数据库连接超时", **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-19T08:00:00+08:00",
        ingest_time="2026-12-19T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text=text,
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop.csv",
        source_line=2,
        batch_date="2026-12-19",
        source_kind="file_drop",
        summary="连接超时",
        handled_by="E1001",
    )
    base.update(overrides)
    return FaultFact(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


# ---------------------------------------------------------------- 只增不改


def test_update_is_rejected_by_database_layer(store):
    """越权 UPDATE 被触发器拒绝（直接 SQL 也拦），原记录不变。"""
    store.insert_fact(_fact("f1"))
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)) as exc_info:
        store.connect().execute(
            "UPDATE fault_facts SET error_text = '篡改' WHERE fact_id = 'f1'",
        )
    assert "APPEND_ONLY_VIOLATION" in str(exc_info.value)
    assert store.get_fact("f1").error_text == "调用订单提交接口时数据库连接超时"


def test_delete_is_rejected_by_database_layer(store):
    """越权 DELETE 被触发器拒绝，原记录仍在。"""
    store.insert_fact(_fact("f1"))
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)) as exc_info:
        store.connect().execute("DELETE FROM fault_facts WHERE fact_id = 'f1'")
    assert "APPEND_ONLY_VIOLATION" in str(exc_info.value)
    assert store.get_fact("f1") is not None


def test_violations_are_audited(store):
    """越权操作落审计：append_violations 记录表/对象/动作/操作人/原因/时间。"""
    store.insert_fact(_fact("f1"))
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        store.attempt_update_fact("f1", operator="E9999", error_text="篡改")
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        store.attempt_delete_fact("f1", operator="E9999")

    violations = store.append_violations()
    assert len(violations) == 2
    assert violations[0]["object_table"] == "fault_facts"
    assert violations[0]["object_id"] == "f1"
    assert violations[0]["action"] == "UPDATE"
    assert violations[0]["operator"] == "E9999"
    assert "APPEND_ONLY_VIOLATION" in violations[0]["reason"]
    assert violations[1]["action"] == "DELETE"
    assert violations[0]["created_at"]
    # 审计后事实层完好
    assert store.fact_count() == 1
    assert store.get_fact("f1") is not None


def test_correction_is_append_not_modify(store):
    """更正＝追加新事实 + 指向被更正事实；原记录保留（触发器不挡 INSERT）。"""
    original = _fact("f-original", text="连接超时（初判：网络）")
    store.insert_fact(original)
    corrected = _fact("f-corrected", text="连接超时（更正：监听器宕机）")
    store.insert_correction(original, corrected)

    assert store.get_fact("f-original").error_text == "连接超时（初判：网络）"  # 原记录未动
    row = store.connect().execute(
        "SELECT corrected_from_fact_id, is_correction FROM fault_facts WHERE fact_id = 'f-corrected'",
    ).fetchone()
    assert row["corrected_from_fact_id"] == "f-original"
    assert row["is_correction"] == 1
    assert store.fact_count() == 2


def test_triggers_exist_in_schema(store):
    """v2 触发器与审计表建成（sqlite_master 可查）。"""
    rows = store.connect().execute(
        "SELECT name FROM sqlite_master WHERE type = 'trigger' OR name = 'append_violations'",
    ).fetchall()
    names = {row["name"] for row in rows}
    assert {"trg_facts_no_update", "trg_facts_no_delete", "trg_facts_fts_sync", "append_violations"} <= names
    assert store.version() == SCHEMA_VERSION


# ---------------------------------------------------------------- FTS5


def test_insert_trigger_syncs_fts_index(store):
    """写入事实后 FTS 同步触发器自动维护索引（无需应用层干预）。"""
    store.insert_fact(_fact("f1", text="报告回传缺少必填字段 reportType"))
    rows = store.connect().execute(
        "SELECT fact_id, tokens FROM fault_facts_fts WHERE fact_id = 'f1'",
    ).fetchall()
    assert len(rows) == 1
    assert rows[0]["tokens"]  # 分词文本非空


def test_fts_search_finds_inserted_facts(store):
    """二元组口径检索：中文短语与错误码都能命中。"""
    store.insert_fact(_fact("f1", text="数据库连接超时"))
    store.insert_fact(_fact("f2", text="报告回传缺少必填字段", interface_code="LIS-REPORT-QUERY"))
    hits = store.fts_search("连接超时")
    assert {"f1"} <= {h["fact_id"] for h in hits}
    code_hits = store.fts_search("ORA-12154")  # 接口码/错误码进分词
    assert code_hits  # 不炸即可；错误码在 interface 列外还来自 summary/shape


def test_rebuild_keeps_result_set_identical(store):
    """索引重建：重建前后对固定查询的结果集逐条相等（含排序）。"""
    queries = ["连接超时", "缺少必填字段", "ORA-12154", "报告"]
    for i in range(6):
        store.insert_fact(_fact(
            f"rb-{i}",
            text=["数据库连接超时", "报告回传缺少必填字段", "锁等待超时回滚",
                  "连接池耗尽", "凭据无效", "网关超时 504"][i],
            interface_code=["HIS-ORDER-SUBMIT", "LIS-REPORT-QUERY", "LIS-REPORT-QUERY",
                            "RIS-IMAGE-UPLOAD", "HIS-ORDER-SUBMIT", "EMR-DOC-SUBMIT"][i],
        ))

    before = {q: store.fts_search(q) for q in queries}
    rebuilt = store.rebuild_fts()
    assert rebuilt == 6
    after = {q: store.fts_search(q) for q in queries}
    assert before == after, "重建前后结果集必须逐条相等"

    # 重建幂等：再来一次仍一致
    store.rebuild_fts()
    assert {q: store.fts_search(q) for q in queries} == before


def test_rebuild_after_violation_attempts_consistent(store):
    """越权尝试被拒后索引与事实层仍一致（失败不产生半条数据）。"""
    store.insert_fact(_fact("f1"))
    with pytest.raises((sqlite3.IntegrityError, sqlite3.OperationalError)):
        store.attempt_update_fact("f1", operator="E9", error_text="x")
    before = store.fts_search("连接超时")
    store.rebuild_fts()
    assert store.fts_search("连接超时") == before
    assert store.fact_count() == 1