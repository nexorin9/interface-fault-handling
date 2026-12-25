"""任务 32：五表证据库 schema 与迁移测试。

断言组对齐 task.json id 32 的 steps：建库后表结构符合预期、迁移脚本连跑两次
结果一致、字段映射说明落库、payload_digest 与 source_ref/source_line 索引建成。
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from ifh.models import FaultFact
from ifh.storage.store import FIELD_MAPPING, SCHEMA_VERSION, EvidenceStore

EXPECTED_TABLES = {
    "schema_migrations", "fault_facts", "fault_batches",
    "retrievals", "writeback_ops", "settings",
}

FACT_COLUMNS = {
    "fact_id", "event_time", "ingest_time", "interface_code", "caller_system",
    "raw_error_code", "normalized_error_code", "error_text", "payload_digest",
    "payload_shape", "source_ref", "source_line", "batch_date", "source_kind",
    "parse_status", "normalize_status", "fault_kind", "state", "created_at",
    "summary", "handled_by", "receipt_id", "card_eligible",
    "corrected_from_fact_id", "is_correction",
}


def _fact(fact_id: str = "fact-0001", **overrides) -> FaultFact:
    base = dict(
        fact_id=fact_id,
        event_time="2026-12-18T08:00:00+08:00",
        ingest_time="2026-12-18T08:05:00+08:00",
        interface_code="HIS-ORDER-SUBMIT",
        caller_system="HIS",
        raw_error_code="ORA-12154",
        normalized_error_code="CONN_TIMEOUT",
        error_text="调用订单提交接口时数据库连接超时",
        payload_digest="c84a17dd8006be99",
        payload_shape="order_type",
        source_ref="drop_normal_8rows.csv",
        source_line=2,
        batch_date="2026-12-18",
        source_kind="file_drop",
        parse_status="可解析",
        normalize_status="精确命中",
        fault_kind="连接类",
        state="采集",
        created_at="2026-12-18T08:05:00+08:00",
        summary="连接超时",
        handled_by="E1001",
        receipt_id="",
    )
    base.update(overrides)
    return FaultFact(**base)


@pytest.fixture()
def store(tmp_path: Path) -> EvidenceStore:
    evidence = EvidenceStore(tmp_path / "evidence.db")
    evidence.migrate()
    yield evidence
    evidence.close()


def _tables(connection: sqlite3.Connection) -> set:
    rows = connection.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table'",
    ).fetchall()
    return {row["name"] for row in rows}


def test_five_tables_built(store, tmp_path):
    """建库后五表 + 迁移版本表齐备。"""
    assert EXPECTED_TABLES <= _tables(store.connect())
    assert store.version() == SCHEMA_VERSION


def test_fact_table_columns_complete(store):
    """fault_facts 列结构与预期一致（含 R7 更正引用列与 R1 出处列）。"""
    rows = store.connect().execute("PRAGMA table_info(fault_facts)").fetchall()
    columns = {row["name"] for row in rows}
    assert FACT_COLUMNS <= columns


def test_required_indexes_built(store):
    """payload_digest 与 source_ref/source_line 索引建成（点回原始记录要快）。"""
    rows = store.connect().execute(
        "SELECT name, sql FROM sqlite_master WHERE type = 'index'",
    ).fetchall()
    names = {row["name"] for row in rows}
    assert "idx_facts_digest" in names
    assert "idx_facts_source" in names
    assert "idx_retrievals_fact" in names
    assert "idx_ops_idem" in names
    source_sql = next(row["sql"] for row in rows if row["name"] == "idx_facts_source")
    assert "source_ref" in source_sql and "source_line" in source_sql


def test_migration_idempotent_twice(tmp_path):
    """迁移脚本连跑两次结果一致（幂等）：版本表逐版本一行、结构不变。"""
    db_path = tmp_path / "evidence.db"
    first = EvidenceStore(db_path)
    version1 = first.migrate()
    tables1 = _tables(first.connect())
    cols1 = {row["name"] for row in first.connect().execute("PRAGMA table_info(fault_facts)")}
    first.close()

    second = EvidenceStore(db_path)
    version2 = second.migrate()
    tables2 = _tables(second.connect())
    cols2 = {row["name"] for row in second.connect().execute("PRAGMA table_info(fault_facts)")}
    migrations = second.connect().execute(
        "SELECT COUNT(*) AS n FROM schema_migrations",
    ).fetchone()
    versions = [row["version"] for row in second.connect().execute(
        "SELECT version FROM schema_migrations ORDER BY version",
    )]
    second.close()

    assert version1 == version2 == SCHEMA_VERSION
    assert tables1 == tables2
    assert cols1 == cols2
    assert migrations["n"] == SCHEMA_VERSION, "迁移版本表不应因重跑而重复记录"
    assert versions == list(range(1, SCHEMA_VERSION + 1))


def test_field_mapping_stored_in_db(store):
    """字段映射说明落库（repo_id/session_id → interface_code/batch_date 等）。"""
    stored = json.loads(store.get_setting("field_mapping"))
    assert stored == FIELD_MAPPING
    assert stored["memory_id"] == "fact_id"
    assert stored["kind"] == "fault_kind"


def test_insert_and_fetch_fact_roundtrip(store):
    """事实写入与读回：字段逐项一致；重复 fact_id 被主键拒绝（只增不覆写）。"""
    fact = _fact()
    store.insert_fact(fact)
    loaded = store.get_fact(fact.fact_id)
    assert loaded is not None
    assert loaded.fact_id == fact.fact_id
    assert loaded.interface_code == fact.interface_code
    assert loaded.payload_digest == fact.payload_digest
    assert loaded.source_ref == fact.source_ref
    assert loaded.source_line == fact.source_line
    assert loaded.card_eligible is True

    with pytest.raises(sqlite3.IntegrityError):
        store.insert_fact(fact)  # 同 fact_id 再插 → 唯一约束拒绝
    assert store.fact_count() == 1


def test_correction_appends_new_fact_keeps_original(store):
    """更正以新事实追加并指向被更正事实，原记录保留（R7 的数据层基础）。"""
    original = _fact("fact-original")
    store.insert_fact(original)
    corrected = _fact("fact-corrected", error_text="连接超时（更正：实为监听器宕机）")
    store.insert_correction(original, corrected)

    assert store.get_fact("fact-original") is not None  # 原记录仍在
    row = store.connect().execute(
        "SELECT corrected_from_fact_id, is_correction FROM fault_facts WHERE fact_id = 'fact-corrected'",
    ).fetchone()
    assert row["corrected_from_fact_id"] == "fact-original"
    assert row["is_correction"] == 1
    assert store.fact_count() == 2


def test_fetch_facts_filters(store):
    """按接口码/来源/状态过滤读取。"""
    store.insert_fact(_fact("f1"))
    store.insert_fact(_fact("f2", interface_code="LIS-REPORT-QUERY", source_kind="db_view"))
    store.insert_fact(_fact("f3", state="已登记(持回执号)"))  # f3 仍是 HIS 接口
    assert len(store.fetch_facts(interface_code="HIS-ORDER-SUBMIT")) == 2  # f1 + f3
    assert len(store.fetch_facts(source_kind="db_view")) == 1
    assert len(store.fetch_facts(state="已登记(持回执号)")) == 1
    assert len(store.fetch_facts()) == 3


def test_batch_roundtrip(store):
    """批次写入与读回：四计数 + 采集状态（R8 三态）齐全。"""
    store.insert_batch({
        "batch_id": "batch-20261218-01", "batch_date": "2026-12-18",
        "source_kind": "file_drop", "source_ref": "drop_normal_8rows.csv",
        "total_rows": 8, "collected": 7, "failures": 1, "duplicate_rows": 0,
        "skipped_rows": 0, "collect_state": "已采到",
        "summary": {"collected": 7},
    })
    batches = store.fetch_batches(batch_date="2026-12-18")
    assert len(batches) == 1
    assert batches[0]["collected"] == 7
    assert batches[0]["failures"] == 1
    assert batches[0]["collect_state"] == "已采到"


def test_retrieval_audit_and_who_cited(store):
    """检索审计：一次检索落一条，可按 fact_id 反查谁引用过。"""
    store.insert_fact(_fact("fact-cited"))
    store.log_retrieval(fact_id="fact-cited", query={"interface_code": "HIS-ORDER-SUBMIT"},
                        rank=1, score=0.85, context_chars=42, queried_by="E2002")
    store.log_retrieval(fact_id="fact-cited", query={"keyword": "连接超时"},
                        rank=2, score=0.6, queried_by="E3003")
    citations = store.who_cited("fact-cited")
    assert len(citations) == 2
    assert {c["queried_by"] for c in citations} == {"E2002", "E3003"}
    assert all(c["query_interface"] or c["query_keyword"] for c in citations)


def test_writeback_ops_ledger(store):
    """写回操作账：动作/对象/结果/错误码/操作人/幂等键/耗时/重试次数可查。"""
    op_id = store.log_writeback_op({
        "action": "writeback", "object_type": "cluster", "object_id": "cand-000",
        "result": "失败", "error_code": "ITSM_409_IN_FLIGHT", "operator": "E1001",
        "idempotency_key": "idem-abc", "duration_ms": 120, "attempts": 2,
        "detail": "在途冲突，等待后重查",
    })
    ops = store.fetch_ops(object_id="cand-000")
    assert len(ops) == 1
    assert ops[0]["op_id"] == op_id
    assert ops[0]["error_code"] == "ITSM_409_IN_FLIGHT"
    assert ops[0]["attempts"] == 2


def test_settings_roundtrip(store):
    """设置表读写。"""
    store.set_setting("ui.reduce_motion", "0", note="减少动效开关")
    assert store.get_setting("ui.reduce_motion") == "0"
    store.set_setting("ui.reduce_motion", "1", note="减少动效开关")
    assert store.get_setting("ui.reduce_motion") == "1"
    assert store.get_setting("not-exist", default="fallback") == "fallback"